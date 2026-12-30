# Plano Tecnico — Higiene de Validacoes, Respostas de Erro e Contrato OpenAPI (`barberflow-api`)

> [!IMPORTANT]
> **Escopo deste documento:** este plano e exclusivamente tecnico/documental para execucao futura no repositorio `barberflow-api`. Nenhuma alteracao de codigo foi feita nesta etapa.

---

## 1. Diagnostico

Durante os testes manuais das rotas no Postman e a revisao seguindo a regra do escoteiro, identificamos cinco inconsistencias pontuais de validacao, padronizacao de erros e contrato OpenAPI:

| Ponto | Onde ocorre | Impacto |
| :--- | :--- | :--- |
| **Reagendamento para a mesma data/horario atual retorna `200 OK` repetidamente** | `scheduling/services.py` (`reschedule_appointment`) | Ao clicar varias vezes para reagendar para o mesmo dia e horario em que o agendamento ja esta, a API executa `UPDATE`s desnecessarios (incluindo alternancia temporaria para `status = CANCELLED`) e emite log falso de `"Appointment rescheduled"`. |
| **404 HTML do Django em rotas `/api/...` invalidas ou IDs nao-UUID** | `app/urls.py` | Quando um cliente envia uma rota inexistente ou um ID fora do formato UUID (ex.: `/appointments/string/`), o roteador do Django devolve HTML padrao em vez de JSON no formato `{"error": {"code": "not_found", ...}}`. |
| **Parametros OpenAPI de ID tipados como `str` em vez de `UUID`** | `app/schemas/` (`scheduling.py`, `catalog.py`, `payments.py`) | Campos de path como `appointment_id`, `service_id`, `barber_id` e `payment_id` nao geram `format: uuid` no OpenAPI, fazendo clientes como Postman/geradores preencherem `"string"` em vez de UUID valido. |
| **Respostas `400` fora do padrao em `accounts/views.py`** | `accounts/views.py` (`OwnerRegistrationView`, `CustomerRegistrationView`, `UserMeView`, `PasswordResetRequestView`, `PasswordResetConfirmView`) | O uso manual de `if serializer.is_valid(): ... return Response(serializer.errors, status=400)` contorna o `custom_exception_handler`, devolvendo erros crus do DRF em vez de `{"error": {"code": "validation_error", ...}}`. |
| **Duplicacao e heranca semantica em `scheduling/views.py`** | `scheduling/views.py` (`WorkingHourListView.get_company` e `AppointmentRescheduleView(AppointmentCancelView)`) | `WorkingHourListView.get_company` reimplementa `get_active_company`; `AppointmentRescheduleView` herda de `AppointmentCancelView` apenas para reaproveitar `get_appointment`. |

---

## 2. Escopo e Decisoes Tecnicas

### 2.1. Reagendamento para o mesmo horario e limpeza de `reschedule_appointment`
- **Rejeitar mesma data e mesmo `start_time`:** antes de validar disponibilidade, verificar se `data["appointment_date"] == appointment.appointment_date and data["start_time"] == appointment.start_time`. Caso positivo, registrar `WARNING` e levantar `ValidationError({"start_time": "O agendamento ja esta marcado para esta data e horario."})` (`400 Bad Request`).
- **Remover alternancia temporaria de `status = CANCELLED`:** adicionar parametro opcional `exclude_appointment_id=None` em `appointment_conflicts(...)` e `validate_available_slot(...)` (`scheduling/selectors.py`).
  - Isso elimina os dois `UPDATE`s temporarios de status em `reschedule_appointment`, mantendo o suporte legitimo a reagendamentos com sobreposicao parcial do proprio horario antigo (ex.: `10:00-10:30` -> `10:15-10:45`), enquanto conflitos com outros agendamentos continuam retornando **`409 Conflict`**.

### 2.2. Handlers `404` e `500` em JSON para `/api/` (`app/urls.py`)
- Registrar `handler404` e `handler500` customizados em `app/urls.py` (ou `app/exceptions.py`):
  - Para requisicoes sob `/api/`, retornar `JsonResponse` com `{"error": {"code": "not_found", "message": "Recurso nao encontrado.", "details": None}}` (`404`) e `{"error": {"code": "internal_server_error", "message": "Ocorreu um erro interno inesperado.", "details": None}}` (`500`).
  - Manter o comportamento padrao do Django para rotas fora de `/api/` (ex.: `/admin/`).

### 2.3. Tipagem `UUID` nos parametros OpenAPI (`app/schemas/`)
- Trocar `type=str` por `type=UUID` (de `uuid import UUID`) nos `OpenApiParameter` de identificadores:
  - `app/schemas/scheduling.py`: `appointment_id_parameter`, `barber_id`, `service_id`.
  - `app/schemas/catalog.py`: `service_id_parameter`, `barber_id_parameter`.
  - `app/schemas/payments.py`: `payment_id_parameter`.

### 2.4. Padronizacao de `is_valid(raise_exception=True)` em `accounts/views.py`
- Substituir `if serializer.is_valid(): ... return Response(serializer.errors, status=400)` por `serializer.is_valid(raise_exception=True)` nas views de `accounts/views.py`.
- Todas as respostas `400` de `accounts` passam a seguir o envelope unico `{"error": {"code": "validation_error", "message": ..., "details": ...}}`.
- Revisar eventuais testes em `accounts/tests/test_views.py` que leiam diretamente chaves antigas de erro `400` sem `response.data["error"]`.

### 2.5. Limpeza estrutural em `scheduling/views.py`
- Em `WorkingHourListView`, reutilizar `get_active_company(self.kwargs["company_slug"])` em vez de reimplementar `get_object_or_404(Company, ...)`.
- Extrair uma classe base/mixin pequena (ex.: `CustomerAppointmentBaseView`) para `get_appointment(company_slug, appointment_id)` usada por `AppointmentCancelView` e `AppointmentRescheduleView`.

### Nao inclui
- Alteracao de regras de limite maximo de reagendamentos por agendamento (`reschedule_count`) ou antecedencia minima — caso necessario no futuro, entra como feature de produto separada.
- Criacao de rotas administrativas de owner (que terao plano proprio).

---

## 3. Arquivos Envolvidos

- `scheduling/selectors.py` e `scheduling/services.py` — checagem de mesma data/horario e `exclude_appointment_id`.
- `scheduling/views.py` — `get_active_company` em `WorkingHourListView` e base compartilhada para `Cancel`/`Reschedule`.
- `app/urls.py` / `app/exceptions.py` — `handler404` e `handler500` em JSON para `/api/`.
- `app/schemas/scheduling.py`, `app/schemas/catalog.py`, `app/schemas/payments.py` — `type=UUID` nos parametros OpenAPI.
- `accounts/views.py` — `serializer.is_valid(raise_exception=True)`.
- `scheduling/tests/`, `accounts/tests/`, `app/tests/` — testes unitarios, de API e de contrato OpenAPI.

---

## 4. Estrategia de Testes

1. **Reagendamento (`scheduling/tests/test_services.py` e `test_views.py`):**
   - Reagendar para a mesma data e `start_time` atual retorna `400 Bad Request` (`ValidationError`).
   - Reagendar com sobreposicao parcial do proprio horario antigo (ex.: `10:00-10:30` -> `10:15-10:45`) continua permitido (`200 OK`) sem alterar status temporariamente.
   - Conflito com outro agendamento continua retornando `409 Conflict`.
2. **Handler JSON 404/500 (`app/tests/`):**
   - Requisicao para `/api/v1/companies/barberflow/appointments/nao-e-uuid/` (inclusive com `DEBUG=False` via `override_settings`) retorna JSON padronizado `404` com `error.code == "not_found"` e `Content-Type: application/json`.
3. **OpenAPI (`scheduling/tests/test_views.py` ou `app/tests/`):**
   - Parametros de UUID no `/api/schema/?format=json` possuem `schema.format == "uuid"`.
4. **Padronizacao `accounts` (`accounts/tests/test_views.py`):**
   - Erros `400` em cadastro, `/me/` e reset de senha retornam o envelope `{"error": {"code": "validation_error", ...}}`.

---

## 5. Ordem Recomendada de Execucao (Branch e Commits Atomicos)

Executar em uma nova branch `fix/api-validation-and-error-hygiene` criada a partir da `main` atualizada:

1. `fix(scheduling): reject same-slot reschedule and use exclude_appointment_id`
2. `fix(api): return JSON 404/500 handlers and standardize accounts 400 errors`
3. `fix(openapi): type UUID parameters and clean scheduling view helpers`
4. `docs(plans): mark API validation and error hygiene plan completed`

### Criterios Objetivos de Conclusao
- [ ] Reagendamento para o mesmo dia e horario rejeitado com `400`, mantendo `exclude_appointment_id` limpo e `409` em conflitos com terceiros.
- [ ] Rotas `/api/` invalidas ou com IDs nao-UUID retornam JSON padronizado (`404`) em vez de HTML.
- [ ] Parametros OpenAPI de ID documentados com `format: uuid`.
- [ ] Views de `accounts` usando `raise_exception=True` com envelope de erro padronizado.
- [ ] Suite validada no Docker com `flake8`, `makemigrations --check`, `manage.py check`, OpenAPI e cobertura >= 90%.
