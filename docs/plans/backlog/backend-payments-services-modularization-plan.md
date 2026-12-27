# Plano Tecnico — Modularizacao de `payments/services` e Ordem de Locks (`fenix-barbershop-api`)

> [!IMPORTANT]
> **Escopo deste documento:** este plano e exclusivamente tecnico/documental para execucao futura no repositorio `fenix-barbershop-api`. Nenhuma alteracao de codigo foi feita nesta etapa.

---

## 1. Diagnostico

A auditoria dos modulos de servico do repositorio mostrou que `accounts`, `notifications`, `loyalty`, `company` e `scheduling` estao enxutos (48 a 266 linhas), enquanto `payments/services.py` atingiu **929 linhas** — maior que todos os outros 5 `services.py` somados — concentrando quatro subdominios distintos alem de quatro pontos especificos de melhoria:

| Ponto | Onde ocorre | Impacto |
| :--- | :--- | :--- |
| **Monolito de 929 linhas** | `payments/services.py` | Mistura criacao de cobranca, webhooks, reconciliacao e expiracao no mesmo arquivo, dificultando leitura, manutencao e revisao de PRs. |
| **Risco de deadlock AB/BA na ordem de locks** | `_confirm_payment_if_paid_at_gateway` / `_expire_payment_and_appointment_locked` (`Appointment` -> `Payment`) vs `reconcile_payment` / `process_payment_webhook` (`Payment` -> `Appointment`) | Se expiracao e reconciliacao/webhook rodarem simultaneamente para o mesmo agendamento, cada transacao pode segurar um lock diferente e aguardar o outro, gerando deadlock no PostgreSQL. |
| **`validate_appointment_payable` verbosa** | `payments/services.py` | Tres blocos `if` estruturalmente identicos para `CANCELLED`, `COMPLETED` e `EXPIRED`. |
| **Duplicacoes pontuais** | `_mark_payment_failed` vs `_mark_terminal_status_locked`; aquisicao de lease em `_reserve_or_acquire_payment` vs `_handle_existing_active_payment` | Codigo repetido para transicao de falha e para `_try_acquire_charge_lease` + `ConflictError` + `refresh_from_db()`. |

---

## 2. Escopo

### Inclui
- Conversao de `payments/services.py` em um pacote modular `payments/services/` mantendo 100% de retrocompatibilidade nos imports via `__init__.py`.
- Padronizacao da ordem de locks (**`Appointment` -> `Payment`**) em todas as transacoes que alteram ambos os modelos.
- Limpeza dos tres pontos de duplicacao mapeados (`UNPAYABLE_APPOINTMENT_STATUS_ERRORS`, reutilizacao de `_mark_terminal_status_locked` e helper `_acquire_lease_or_conflict`).
- Alinhamento dos testes e validacao completa via Docker (PostgreSQL 15).

### Nao inclui
- Refatoracao de `services.py` de outros apps (`accounts`, `company`, `loyalty`, `notifications`, `scheduling`), que ja estao enxutos.
- Alteracao de contratos HTTP, rotas, serializers, schemas OpenAPI ou regras de negocio externas.

---

## 3. Arquitetura Alvo do Pacote `payments/services/`

```text
payments/
  services/
    __init__.py         # Re-exporta a API publica e constantes usadas externamente
    common.py           # Constantes, helpers de lock/status e confirmacao de agendamento
    charges.py          # Criacao de cobranca Pix, idempotency_key, lease e savepoint
    webhooks.py         # Parsing e processamento idempotente de webhooks
    reconciliation.py   # Reconciliacao periodica de pagamentos presos
    expiration.py       # Expiracao automatica de Pix e agendamentos abandonados
```

### Responsabilidade de cada modulo
- **`common.py`:** constantes compartilhadas (`PAYMENT_CHARGE_LEASE_SECONDS`, `CHARGE_METADATA_FIELDS`, `TERMINAL_PROVIDER_STATUS_MAP`, `EXPIRE_OUTCOME_KEYS`), `_parse_uuid`, `_fill_missing_charge_fields`, `_apply_paid_status_locked`, `_mark_terminal_status_locked`, `_fetch_gateway_status_for_payment`, `confirm_paid_appointment` e `cancel_pending_payments_for_appointment`.
- **`charges.py`:** `build_payment_idempotency_key`, `build_payment_notification_url`, `validate_appointment_payable` (com `UNPAYABLE_APPOINTMENT_STATUS_ERRORS`), `get_existing_payment_for_idempotency_key`, `_try_acquire_charge_lease`, `_acquire_lease_or_conflict`, `_handle_existing_active_payment`, `_reserve_or_acquire_payment`, `create_payment_for_appointment`, `ensure_payment_charge` e `apply_charge_result` (reutilizando `_mark_terminal_status_locked` no caso `FAILED`).
- **`webhooks.py`:** `_find_payment_for_webhook` e `process_payment_webhook`.
- **`reconciliation.py`:** `_reconcile_missing_at_gateway_locked`, `_apply_reconciliation_status_locked`, `reconcile_payment` e `reconcile_stuck_payments`.
- **`expiration.py`:** `_confirm_payment_if_paid_at_gateway`, `_expire_payment_and_appointment_locked`, `expire_payment`, `_expire_abandoned_appointments` e `expire_unpaid_payments_and_appointments`.
- **`__init__.py`:** re-exporta todas as funcoes e constantes publicas consumidas por `payments/views.py`, `payments/tasks.py`, `scheduling/admin.py`, `scheduling/services.py` e `payments/tests/`.

---

## 4. Padronizacao da Ordem de Locks (Prevencao de Deadlock AB/BA)

**Regra unica:** sempre que uma transacao atualizar `Payment` e `Appointment`, adquirir os locks no PostgreSQL na ordem **`Appointment` -> `Payment`**:

1. `_reserve_or_acquire_payment`: ja trava `Appointment` primeiro e depois `Payment`.
2. `_confirm_payment_if_paid_at_gateway` e `_expire_payment_and_appointment_locked`: ja travam `Appointment` antes de `Payment`.
3. `reconcile_payment`: como ja possui `payment.appointment_id` antes da transacao, travar `Appointment.objects.select_for_update().filter(id=payment.appointment_id).first()` **antes** de `Payment.objects.select_for_update()`.
4. `process_payment_webhook`: quando localizar `payment` em `ACTIVE_STATUSES` e `webhook_result.paid` for verdadeiro, garantir que a busca inicial ou lock respeite a ordem consistente (ex.: localizar `appointment_id` ou travar `Appointment` antes de `confirm_paid_appointment` quando aplicavel sem quebrar a transacao unica de webhook).

---

## 5. Cuidados com `unittest.mock.patch` e Logger Names

- **Alvos de `patch(...)` nos testes:**
  - `payments/tests/` e `scheduling/tests/` usam `patch("payments.services.get_payment_gateway", ...)` e `patch("payments.services.send_appointment_confirmation_email.delay")` (e similares).
  - Ao dividir em submodulos (`charges.py`, `webhooks.py`, `reconciliation.py`, `expiration.py`, `common.py`), os submodulos devem resolver `get_payment_gateway` / `send_appointment_confirmation_email` de forma compativel com o pacote `payments.services` **ou** os testes devem ser atualizados para apontar para o modulo exato onde o simbolo e chamado — escolhendo uma estrategia limpa e consistente (preferindo atualizar imports/patches explicitamente nos testes ou usar fachada coerente no pacote sem magia obscura).
- **Hierarquia de logs:**
  - `payments/tests/test_logging.py` usa `self.assertLogs("payments.services", level="INFO")`.
  - Como `logging.getLogger("payments.services.charges")` propaga para `"payments.services"` quando `propagate=True` (padrao) ou usando `logging.getLogger("payments.services")` / loggers filhos configurados em `LOGGING`, validar que `assertLogs("payments.services", ...)` continua capturando todos os eventos esperados sem quebrar testes de log.

---

## 6. Estrategia de Execucao em Commits Atomicos

Executar em uma nova branch (`refactor/payments-services-package`) criada a partir da `main` atualizada, **dividindo em commits pequenos e semanticos**:

1. `refactor(payments): normalize lock ordering and clean service helpers` — aplicar `UNPAYABLE_APPOINTMENT_STATUS_ERRORS`, `_acquire_lease_or_conflict`, reutilizacao de `_mark_terminal_status_locked` e padronizacao de lock `Appointment` -> `Payment`.
2. `refactor(payments): split payments services into modular package` — converter `payments/services.py` em `payments/services/` (`__init__.py`, `common.py`, `charges.py`, `webhooks.py`, `reconciliation.py`, `expiration.py`).
3. `test(payments): align test patches and cover lock ordering` — ajustar alvos de mock se necessario e validar cobertura >= 90%.
4. `docs(plans): mark payments services modularization plan completed` — atualizar checkboxes e mover o plano para `docs/plans/completed/`.

### Criterios Objetivos de Conclusao
- [ ] `payments/services/` organizado em submodulos coesos (`common.py`, `charges.py`, `webhooks.py`, `reconciliation.py`, `expiration.py`, `__init__.py`).
- [ ] Ordem de locks padronizada (`Appointment` -> `Payment`) eliminando risco de deadlock AB/BA.
- [ ] `validate_appointment_payable` declarativa e duplicacoes de lease/`_mark_payment_failed` removidas.
- [ ] Compatibilidade de `assertLogs("payments.services", ...)` e todos os `patch(...)` preservada.
- [ ] Suite validada no Docker com `flake8`, `makemigrations --check`, `manage.py check`, OpenAPI e cobertura >= 90%.
