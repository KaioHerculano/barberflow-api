# Plano Tecnico — Correcao do Schema OpenAPI de Agendamentos e `409 Conflict` (`barberflow-api`)

> [!NOTE]
> **Status:** Concluido na branch `fix/openapi-appointments-schema` (264 testes passando, 97% de cobertura total).

---

## 1. Diagnostico

Ao gerar o contrato OpenAPI via `drf-spectacular` e tipar o frontend com `openapi-typescript`, identificamos inconsistencias no contrato e no status HTTP de conflito de agenda:

| Ponto | Causa no Codigo | Impacto |
| :--- | :--- | :--- |
| **Respostas de `GET` e `POST` misturadas em `/api/v1/companies/{company_slug}/appointments/`** | `AppointmentListCreateView` aplicava o mesmo decorador `@appointment_create_list_schema` nos metodos `get` e `post`. | O `POST` documentava `200: Appointment[]` + `201: Appointment` (gerando uniao `Appointment \| Appointment[]` no cliente), e o `GET` herdava `201` e `requestBody`. |
| **Conflito de horario retornando `400` em vez de `409`** | `validate_available_slot` (`scheduling/selectors.py`) levantava `ValidationError` quando `appointment_conflicts(...)` era verdadeiro. | Tanto `POST .../appointments/` quanto `PATCH .../reschedule/` retornavam `400 Bad Request` em vez de `409 Conflict` (`ConflictError`). |
| **`GET /appointments/` retornando `200 []` para empresa inexistente/inativa** | `AppointmentListCreateView.get_queryset` filtrava apenas por `company__slug` sem validar `get_active_company(company_slug)`. | Inconsistente com `POST` e demais rotas por `company_slug`, que retornam `404 Not Found`. |
| **Schema compartilhado em `/api/v1/accounts/me/`** | `UserMeView` usava o mesmo `@user_me_schema` em `get` e `patch`. | O `GET` herdava `requestBody` (`UserMeUpdateSerializer`) e `400`. |

---

## 2. Escopo e Decisoes Tecnicas

1. **Padronizacao de conflito de agenda (`409 Conflict`):**
   - Trocar `ValidationError` por `ConflictError("Horário indisponível para este barbeiro.")` em `validate_available_slot` (`scheduling/selectors.py`), garantindo resposta `HTTP 409` com `error.code = "conflict"` tanto na criacao quanto no reagendamento.
2. **Validacao de empresa ativa no `GET /appointments/`:**
   - Chamar `get_active_company(company_slug)` em `AppointmentListCreateView.get_queryset`, retornando `404 Not Found` para `company_slug` inexistente ou inativo e `200 []` quando a empresa existe e o cliente nao possui agendamentos.
3. **Separacao dos schemas OpenAPI por metodo HTTP:**
   - Substituir `appointment_create_list_schema` por `appointment_list_schema` (`GET`: `200: AppointmentSerializer(many=True)`, `401`, `404`, sem `request` nem `201`) e `appointment_create_schema` (`POST`: `request=AppointmentCreateSerializer`, `201: AppointmentSerializer`, `400`, `401`, `404`, `409`, sem `200`).
   - Atualizar `appointment_reschedule_schema` (`PATCH`) para documentar `409` em conflito de horario.
   - Substituir `user_me_schema` por `user_me_retrieve_schema` (`GET`: `200`, `401`) e `user_me_update_schema` (`PATCH`: `request=UserMeUpdateSerializer`, `200`, `400`, `401`).
4. **Testes de regressao:**
   - Atualizar testes de conflito em `scheduling/tests/test_services.py` e `scheduling/tests/test_logging.py` para `ConflictError` (preservando `ValidationError` para cancelamento/conclusao).
   - Adicionar testes em `scheduling/tests/test_views.py` para `404` no `GET`, `409` no `POST` e `PATCH /reschedule/`, e regressao no contrato `/api/schema/?format=json`.

---

## 3. Arquivos Alterados

- `scheduling/selectors.py` — `ConflictError` em `validate_available_slot`.
- `scheduling/views.py` — `get_active_company` em `get_queryset` e decoradores separados `appointment_list_schema` / `appointment_create_schema`.
- `app/schemas/scheduling.py` — `appointment_list_schema`, `appointment_create_schema` e `409` em `appointment_reschedule_schema`.
- `app/schemas/accounts.py` e `accounts/views.py` — `user_me_retrieve_schema` e `user_me_update_schema`.
- `scheduling/tests/test_services.py`, `scheduling/tests/test_logging.py`, `scheduling/tests/test_views.py` — cobertura de `409`, `404` e regressao OpenAPI.

---

## 4. Validacao e Criterios de Conclusao

- [x] `GET /api/v1/companies/{company_slug}/appointments/` documenta apenas `200: Appointment[]`, `401` e `404` (sem `201` e sem `requestBody`).
- [x] `POST /api/v1/companies/{company_slug}/appointments/` documenta `201: Appointment`, `400`, `401`, `404` e `409` (sem `200`).
- [x] Conflito de horario retorna `409 Conflict` (`error.code = "conflict"`) em `POST` e `PATCH /reschedule/`.
- [x] `GET /api/v1/accounts/me/` e `PATCH /api/v1/accounts/me/` com schemas separados.
- [x] `flake8 .`, `makemigrations --check`, `manage.py check`, `spectacular --validate` e `coverage` >= 90% validados no Docker (264 testes passando, 97% de cobertura).
