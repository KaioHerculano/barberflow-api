# Fluxos principais

## Criar empresa e owner

```http
POST /api/v1/accounts/register/owner/
```

```json
{
  "company_name": "BarberFlow Centro",
  "company_slug": "barberflow-centro",
  "full_name": "Owner BarberFlow",
  "email": "owner@example.com",
  "password": "StrongPass123!"
}
```

Resultado: cria `Company`, cria usuario owner e cria vinculo `CompanyEmployee` com role `OWNER`.

## Criar cliente

```http
POST /api/v1/accounts/register/customer/
```

```json
{
  "full_name": "Cliente BarberFlow",
  "email": "cliente@example.com",
  "phone": "65999999999",
  "password": "StrongPass123!",
  "password_confirmation": "StrongPass123!"
}
```

Resultado: cria usuario e `CustomerProfile`.

## Transformar usuario comum em barbeiro

1. O usuario comum se cadastra como cliente.
2. O owner faz login.
3. O owner cria convite.

```http
POST /api/v1/companies/{company_slug}/staff-invitations/
Authorization: Bearer owner-access-token
```

```json
{
  "email": "barbeiro@example.com",
  "full_name": "Barbeiro BarberFlow",
  "service_ids": ["00000000-0000-0000-0000-000000000000"]
}
```

Em desenvolvimento, sem `RESEND_API_KEY`, a resposta inclui:

```json
{
  "dev_invitation_url": "http://localhost:3000/invitations/token-do-convite"
}
```

4. O convidado consulta o convite, se quiser.

```http
GET /api/v1/invitations/{token}/
```

5. O convidado aceita o convite.

Usuario ja cadastrado deve estar autenticado com o mesmo e-mail do convite:

```http
POST /api/v1/invitations/{token}/accept/
Authorization: Bearer invited-user-access-token
```

```json
{}
```

Usuario ainda inexistente pode aceitar informando dados de criacao:

```json
{
  "full_name": "Barbeiro BarberFlow",
  "password": "StrongPass123!",
  "password_confirmation": "StrongPass123!"
}
```

Resultado: cria ou reutiliza usuario, cria vinculo `CompanyEmployee` com role `BARBER` e cria os vinculos de servicos.

## Consultar catalogo publico

```http
GET /api/v1/companies/{company_slug}/services/
GET /api/v1/companies/{company_slug}/barbers/
GET /api/v1/companies/{company_slug}/working-hours/
```

## Consultar disponibilidade

```http
GET /api/v1/companies/{company_slug}/scheduling/availability/?date=2026-07-25&barber_id={barber_id}&service_id={service_id}
```

Resultado:

```json
[
  {
    "start_time": "09:00",
    "end_time": "09:30"
  }
]
```

## Criar agendamento

```http
POST /api/v1/companies/{company_slug}/appointments/
Authorization: Bearer customer-access-token
```

```json
{
  "service_id": "00000000-0000-0000-0000-000000000000",
  "barber_id": "00000000-0000-0000-0000-000000000000",
  "appointment_date": "2026-07-25",
  "start_time": "09:00",
  "notes": "Preferencia por corte baixo"
}
```

Resultado: cria agendamento `pending`. O horario ja fica reservado porque agendamentos pendentes bloqueiam a agenda.

## Criar pagamento do agendamento

```http
POST /api/v1/payments/create/
Authorization: Bearer customer-access-token
Idempotency-Key: payment-create-key
```

```json
{
  "appointment_id": "00000000-0000-0000-0000-000000000000"
}
```

Resultado: inicia a cobranca em `initiated` e transiciona para `pending` apos confirmacao do gateway, retornando o pagamento ativo do agendamento autenticado com o valor do servico e prevenindo cobrancas duplicadas via `Idempotency-Key` e controle de lease.

Quando `PAYMENT_GATEWAY=mercado_pago`, a resposta inclui dados de Pix retornados pelo gateway, como `payment_code`, `qr_code_base64` e `checkout_url`.

Agendamentos cancelados, concluidos, expirados ou que ja possuem pagamento `paid` nao podem gerar novo pagamento.

## Consultar pagamento

```http
GET /api/v1/payments/{payment_id}/
Authorization: Bearer customer-access-token
```

## Confirmar pagamento por webhook

```http
POST /api/v1/payments/webhook/
```

Resultado: processa o evento de forma idempotente. Quando o gateway informa pagamento aprovado para um pagamento ativo (`initiated` ou `pending`), o pagamento vira `paid`, o agendamento vira `confirmed` e o e-mail de confirmacao e disparado.

## Reconciliacao periodica e expiracao automatica

Os pagamentos possuem os status `initiated`, `pending`, `paid`, `failed`, `cancelled` e `expired`. Duas tasks periodicas agendadas pelo Celery Beat garantem consistencia mesmo sem recebimento de webhook ou em caso de abandono:

- **Reconciliacao (`reconcile_stuck_payments_task`):** consulta pagamentos `mercado_pago` presos em `initiated` ou `pending` (por `provider_payment_id` ou `external_reference`), atualizando para `paid` (confirmando o agendamento e disparando o e-mail de confirmacao), `pending`, `cancelled` ou `failed` (apos o prazo de tolerancia `PAYMENT_INITIATED_GRACE_MINUTES`). Executa com lock distribuido no Redis (`payments:lock:reconcile_stuck_payments`) e isolamento de falhas por item no lote.
- **Expiracao automatica (`expire_unpaid_payments_and_appointments_task`):** expira pagamentos ativos vencidos para `expired` e transiciona agendamentos `pending` correspondentes (bem como agendamentos `pending` abandonados sem pagamento apos `APPOINTMENT_PENDING_TTL_MINUTES`) para `expired`, liberando o horario em `list_available_slots`. Para `mercado_pago`, consulta o status no gateway antes de expirar: se o pagamento ja estiver `approved`, confirma como `paid` (nunca expira) e, em erro transitorio, adia a expiracao para a proxima rodada. Protegida pelo lock distribuido `payments:lock:expire_unpaid_payments`.

## Cancelar agendamento

```http
PATCH /api/v1/companies/{company_slug}/appointments/{appointment_id}/cancel/
Authorization: Bearer customer-access-token
```

Resultado: cancela o agendamento e tambem cancela pagamentos pendentes vinculados a ele. Pagamentos ja pagos nao sao alterados automaticamente.

## Concluir agendamento e gerar pontos

```http
PATCH /api/v1/companies/{company_slug}/appointments/{appointment_id}/complete/
Authorization: Bearer owner-or-barber-access-token
```

Resultado: marca o agendamento como `completed` e gera 1 ponto para o cliente, caso esse agendamento ainda nao tenha pontuado.

Somente o owner da empresa ou o barbeiro responsavel pelo atendimento podem concluir o agendamento.

## Reagendar agendamento

```http
PATCH /api/v1/companies/{company_slug}/appointments/{appointment_id}/reschedule/
Authorization: Bearer customer-access-token
```

```json
{
  "appointment_date": "2026-07-26",
  "start_time": "10:30"
}
```

## Consultar fidelidade

```http
GET /api/v1/loyalty/me/
Authorization: Bearer customer-access-token
```

Com filtro por empresa:

```http
GET /api/v1/loyalty/me/?company_slug=barberflow-centro
Authorization: Bearer customer-access-token
```

## Consultar historico de pontos

```http
GET /api/v1/loyalty/transactions/
Authorization: Bearer customer-access-token
```

## Resgatar pontos

```http
POST /api/v1/loyalty/redeem/
Authorization: Bearer customer-access-token
```

```json
{
  "company_slug": "barberflow-centro",
  "points": 3,
  "description": "Resgate de beneficio no balcao"
}
```
