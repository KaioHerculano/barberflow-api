# Plano Tecnico — Ciclo 2: Prateleira de Barbearias e Dashboard Owner/Barber (`barberflow-api`)

> [!IMPORTANT]
> **Escopo deste documento:** este plano e exclusivamente tecnico/documental para execucao futura no repositorio `barberflow-api`. Nenhuma alteracao de codigo foi feita nesta etapa.

---

## 1. Objetivo e Visao do Ciclo 2

Evoluir a `barberflow-api` em PRs pequenos e incrementais para desbloquear no frontend (`barberflow-web`):

1. Redirecionamento inteligente pos-login (`OWNER`/`BARBER` vs `CUSTOMER`).
2. Prateleira publica de barbearias cadastradas ("Explorar barbearias") com filtros por busca, cidade e UF.
3. Vitrine completa com nome oficial, endereco, WhatsApp comercial e integracao com Google Maps.
4. Dashboard operacional do dono e do barbeiro (agenda, servicos, expediente, equipe e metricas).

---

## 2. Arquitetura e Decisoes Alinhadas (`codebase-design` + TDD)

1. **Model `Company` (`company/models.py`):**
   - Todos os novos campos opcionais (`blank=True, default=""`, ou `null=True, blank=True` em `latitude`/`longitude`) para nao quebrar cadastros existentes nem o onboarding rapido de `POST /api/v1/accounts/register/owner/`.
   - **Remover `Company.phone`:** o campo `phone` de `Company` nao e utilizado em nenhuma rota/fluxo e sera substituido por `whatsapp` (o telefone pessoal do cliente/usuario em `User.phone` permanece intacto). Migrar `address` para nao-nulo (`default=""`).
   - Google Places API sera usada apenas no fluxo de cadastro/edicao pelo dono para persistir os campos de endereco/localizacao no PostgreSQL; toda leitura publica le exclusivamente do PostgreSQL (0 chamadas externas por visualizacao).

   **Preview da tabela `company_company` apos o PR 1:**

   ```mermaid
   erDiagram
       COMPANY {
           uuid id PK
           varchar name
           varchar slug UK
           text description
           varchar whatsapp
           varchar zip_code
           varchar address
           varchar neighborhood
           varchar city
           varchar state
           varchar google_place_id
           varchar google_maps_url
           decimal latitude
           decimal longitude
           boolean is_active
           timestamp created_at
           timestamp updated_at
       }
   ```

   **Detalhamento das colunas:**

   | Campo | Tipo Django | Regras / Default / Indice | Uso |
   | :--- | :--- | :--- | :--- |
   | `id` | `UUIDField` | PK (`default=uuid.uuid4`, `editable=False`) | Identificador unico |
   | `name` | `CharField(255)` | Obrigatorio | Nome oficial da barbearia |
   | `slug` | `SlugField(100)` | `unique=True` | Slug publico na URL |
   | `description` | `TextField` | `blank=True, default=""` | Bio curta da barbearia |
   | `whatsapp` | `CharField(20)` | `blank=True, default=""`, normalizado (`55` + 10–11 digitos) | Contato comercial (`wa.me`) |
   | `zip_code` | `CharField(9)` | `blank=True, default=""`, formato `XXXXX-XXX` | CEP |
   | `address` | `CharField(255)` | `blank=True, default=""` | Logradouro/numero |
   | `neighborhood` | `CharField(120)` | `blank=True, default=""` | Bairro (incluido em `?search=`) |
   | `city` | `CharField(120)` | `blank=True, default=""`, `db_index=True` | Cidade (filtro `?city=`) |
   | `state` | `CharField(2)` | `choices=BrazilianState.choices` (27 UFs), `blank=True, default=""`, indice `(state, city)` | UF (filtro `?state=`) |
   | `google_place_id` | `CharField(255)` | `blank=True, default=""` | ID do lugar no Google Places |
   | `google_maps_url` | `URLField(500)` | `blank=True, default=""`, HTTPS + whitelist Google Maps | Link direto para o mapa |
   | `latitude` | `DecimalField(9, 6)` | `null=True, blank=True` (par obrigatorio com `longitude`, `-90..90`) | Coordenada geografica |
   | `longitude` | `DecimalField(9, 6)` | `null=True, blank=True` (par obrigatorio com `latitude`, `-180..180`) | Coordenada geografica |
   | `is_active` | `BooleanField` | `default=True` | Visibilidade publica e operacao |
   | `created_at` | `DateTimeField` | `auto_now_add=True` | Auditoria |
   | `updated_at` | `DateTimeField` | `auto_now=True` | Auditoria |
2. **Modulo profundo de validacao (`company/validators.py`):**
   - Centralizar em um unico modulo (chamado pelo serializer e por `Company.clean()`):
     - `normalize_whatsapp`: remove mascara, prefixa `55` quando vier com 10–11 digitos e rejeita comprimentos invalidos.
     - `normalize_zip_code`: valida 8 digitos e normaliza para `XXXXX-XXX`.
     - `validate_google_maps_url`: exige `https://` + whitelist estrita de dominios oficiais do Google Maps (`maps.app.goo.gl`, `goo.gl/maps/...`, `maps.google.com(.br)`, `google.com(.br)/maps...`).
     - `validate_coordinates_pair`: exige `latitude` e `longitude` sempre em par valido (`-90..90` e `-180..180`).
3. **Relacionamentos e seletores sem N+1 (`company/selectors.py`):**
   - Adicionar `related_name="memberships"` e `related_name="employees"` em `CompanyEmployee`.
   - Calcular `services_count` (ativos) e `barbers_count` (`BARBER` ativos com usuario ativo) via `annotate(Count(..., distinct=True, filter=Q(...)))`.
4. **Paginacao isolada (`CompanyPagination`):**
   - Aplicar `PageNumberPagination` (`{count, next, previous, results}`, `page_size=12`, `?page_size=` ate `50`, ordenacao por `name`) **exclusivamente** em `GET /api/v1/companies/`, preservando o contrato de array direto das demais rotas.
5. **Vitrine vs edicao do owner:**
   - Vitrine (`GET /api/v1/companies/` e `GET /api/v1/companies/{company_slug}/`) inclui `zip_code` e nunca expoe dados privados do owner; `google_place_id` e exposto no detalhe `GET /companies/{company_slug}/` e no retorno do `PATCH`.
6. **Memberships em `/api/v1/accounts/me/`:**
   - `GET` e `PATCH /api/v1/accounts/me/` retornam `memberships: []` apenas com vinculos ativos (`is_active=True`) em empresas ativas (`company__is_active=True`), ordenados por `company__name`.

---

## 3. Blocos de Entrega (Escopo Funcional)

### Bloco 1 — Prioridade Alta (Login Inteligente, Prateleira e Vitrine)
- `GET` e `PATCH /api/v1/accounts/me/` enriquecidos com `memberships`.
- `GET /api/v1/companies/` (`AllowAny`, paginado, filtros `?search=`, `?state=`, `?city=`).
- `GET /api/v1/companies/{company_slug}/` (`AllowAny`, `200`/`404`).
- `PATCH /api/v1/companies/{company_slug}/` (`OWNER` da empresa, `403` demais roles/empresas).

### Bloco 4 — Ajustes de OpenAPI Pendentes (Regra do Escoteiro)
- `PATCH .../appointments/{appointment_id}/cancel/` e `PATCH .../appointments/{appointment_id}/complete/`: anotar `request=None` no `@extend_schema` para remover o `requestBody` `PatchedAppointment`.
- `GET .../scheduling/availability/`: tipar query param `date` com `OpenApiTypes.DATE` (`format: "date"`).
- Atualizar `SPECTACULAR_SETTINGS["VERSION"]` para `"0.3.0"`.

### Bloco 2 — Prioridade Media (Dashboard Operacional Owner / Barber)
- `GET /api/v1/companies/{company_slug}/staff/appointments/` (`OWNER` ve todos; `BARBER` ve apenas os seus; `CUSTOMER` recebe `403`; filtros `?date=`, `?date_from=`, `?date_to=`, `?status=`, `?barber_id=`; payload com `customer_name` e `customer_phone`) + `PATCH .../staff/appointments/{appointment_id}/cancel/`.
- CRUD de Servicos (`OWNER`): `POST`, `PATCH` e `DELETE` (soft-delete `is_active=False`).
- Gestao de Expediente (`OWNER`): `POST`, `PATCH` e `DELETE` em `working-hours` (ou `PUT` em lote).
- Gestao de Equipe e Convites (`OWNER`): `GET .../staff-invitations/`, `PATCH .../barbers/{barber_id}/services/` e `PATCH .../barbers/{barber_id}/`.

### Bloco 3 — Prioridade Futura (Metricas do Dashboard)
- `GET /api/v1/companies/{company_slug}/dashboard/summary/` (`OWNER`, `?date_from=&date_to=` com default no mes atual).

---

## 4. Estrategia de Testes (3 Seams)

1. **Seam 1 — Validacao de dominio (`company/validators.py` e `Company.clean()`):** normalizacao de `whatsapp`, `zip_code`, whitelist HTTPS de `google_maps_url`, par/faixa de coordenadas e `BrazilianState`.
2. **Seam 2 — HTTP/API (`APITestCase`):** `memberships` em `/me/`, paginacao/filtros/contagens ativas na prateleira, RBAC e isolamento multi-tenant (`OWNER` empresa A vs empresa B, `BARBER`, `CUSTOMER` -> `403`).
3. **Seam 3 — Contrato OpenAPI (`/api/schema/?format=json`):** `request=None` em `cancel`/`complete`, `format: "date"` em `availability`, `info.version`, paginacao e separacao de schemas `GET`/`PATCH`.

---

## 5. Quebra em PRs Pequenos e Incrementais

1. **PR 1 (`feat/cycle2-company-model-and-me-memberships`):** campos da model `Company` + `BrazilianState` + `company/validators.py` + `related_name` em `CompanyEmployee` + migracao gerada via `makemigrations` + `memberships` em `GET`/`PATCH /api/v1/accounts/me/`.
2. **PR 2 (`feat/cycle2-company-public-showcase`):** `company/selectors.py`, `CompanyPagination`, `GET /api/v1/companies/` (filtros `?search=`, `?state=`, `?city=`) e `GET /api/v1/companies/{company_slug}/`.
3. **PR 3 (`feat/cycle2-company-owner-update-and-openapi`):** `PATCH /api/v1/companies/{company_slug}/` (`OWNER` + isolamento multi-tenant) + Bloco 4 OpenAPI (`request=None` em `cancel`/`complete`, `OpenApiTypes.DATE` em `availability`, `VERSION = "0.3.0"`).
4. **PR 4 (`feat/cycle2-staff-appointments`):** `GET /api/v1/companies/{company_slug}/staff/appointments/` + `PATCH .../staff/appointments/{appointment_id}/cancel/`.
5. **PR 5 (`feat/cycle2-owner-services-and-working-hours`):** CRUD de servicos (`POST`/`PATCH`/`DELETE` soft-delete) e gestao de expediente (`working-hours`) para `OWNER`.
6. **PR 6 (`feat/cycle2-owner-team-management`):** `GET .../staff-invitations/`, `PATCH .../barbers/{barber_id}/services/` e `PATCH .../barbers/{barber_id}/`.
7. **PR 7 (`feat/cycle2-owner-dashboard-summary`):** `GET /api/v1/companies/{company_slug}/dashboard/summary/`.

### Criterios Objetivos de Conclusao
- [ ] PR 1 concluido (`Company` + `validators.py` + `makemigrations` + `/me/` `memberships`).
- [ ] PR 2 concluido (prateleira paginada + detalhe publico sem N+1).
- [ ] PR 3 concluido (`PATCH /companies/{company_slug}/` + ajustes OpenAPI do Bloco 4 + `VERSION = "0.3.0"`).
- [ ] PRs 4, 5 e 6 concluidos (Bloco 2: agenda staff, servicos, expediente e equipe).
- [ ] PR 7 concluido (Bloco 3: metricas do dashboard).
- [ ] Suite validada no Docker em cada PR com `flake8`, `makemigrations --check`, `manage.py check`, OpenAPI e cobertura >= 90%.
