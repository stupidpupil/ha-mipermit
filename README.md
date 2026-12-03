# MiPermit Integration for Home Assistant

This is a custom integration for Home Assistant that adds service actions to query and activate visitor parking permits using [MiPermit](https://mipermit.com/).


> [!CAUTION]
> This project includes code produced with a "generative AI". This is documented here for transparency.


## Requirements

This integration needs a 'headless' browser that understands the Chrome DevTools Protocol (CDP) over a websocket.

The easiest way to set this up is probably [alexbelgium's _Browserless Chrome_ Home Assistant add-on](https://github.com/alexbelgium/hassio-addons/tree/master/browserless_chrome), and this integration assumes that you're using this by default.


## License

This project uses the MIT license.

> [!WARNING]
> This project is entirely unaffiliated with MiPermit Ltd, and any of MiPermit's partners, suppliers or customers.

## Installation

> [!CAUTION]
> This integration is offered **without any warranty**. 
> It may break at any time and you will be liable for any consequences.
> I will **not** be paying your parking tickets.


[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=stupidpupil&repository=ha-mipermit&category=integration)

> [!TIP]
> You can create a unique 'member login' for Home Assistant to login into MiPermit in the [_Members & Vehicles_](https://secure.mipermit.com/root/Account/MemberManagement.aspx) section of the MiPermit website.



## Example action calls and responses

### `mipermit.get_permits`

Retrieves all currently **active** visitor permits for a given operator.

| Parameter  | Type   | Required | Description                                          |
|------------|--------|----------|------------------------------------------------------|
| `operator` | string | Yes      | Car park operator name (e.g. `Cardiff City Council`) |


```yaml
action: mipermit.get_permits
data:
  operator: "Cardiff City Council"
```

```yaml
success: true

permits:
  - registration: BD51SMR
    valid: 01/06/2026 15:22 to 16:22
    remaining_time: 1 hour
    status: Active # Only Active permits are returned
```

---

### `mipermit.activate_permit`

Activates a new visitor permit.

| Parameter      | Type    | Required | Description                                                           |
|----------------|---------|----------|-----------------------------------------------------------------------|
| `operator`     | string  | Yes      | Car park operator name (e.g. `Cardiff City Council`)                  |
| `registration` | string  | Yes      | Vehicle registration number (e.g. `BD51SMR`)                         |
| `permit_type`  | string  | Yes      | Case-sensitive regex matched against permit type options (e.g. `Red`) |
| `duration`     | integer | Yes      | Duration in whole hours, 1–100 (e.g. `1`)                            |


```yaml
action: mipermit.activate_permit
data:
  operator: "Cardiff City Council"
  registration: "BD51SMR"
  permit_type: "Red"
  duration: 1
```

```yaml
success: true

permit:
  registration: BD51SMR
  valid: 01/06/2026 15:23 to 16:23
  remaining_time: 1 hour
  status: Active

all_active_permits:
  - registration: BD51SMR
    valid: 01/06/2026 15:23 to 16:23
    remaining_time: 1 hour
    status: Active

```


## Notes

- Each action opens a fresh browser context in the remote Browserless instance,
  logs in to MiPermit, and navigates the site. Expect each call to take 10–30
  seconds depending on network conditions.

- On failure, actions return `success: false` with an `error` message. If
  `activate_permit` fails *after* the permit was submitted (e.g. the page
  didn't load afterwards), the response also has `outcome_unknown: true`. The
  permit may well have been issued, so **check before retrying**:

  ```yaml
  success: false
  outcome_unknown: true
  error: "The permit was submitted but the result could not be verified; check MiPermit before retrying. (…)"
  ```

- Overlapping `activate_permit` calls for the same account run one at a time,
  and each action gives up after 3 minutes.

- The `permit_type` parameter is a **case-sensitive JavaScript regular
  expression**, so `Red` matches
  `"(762 available) - Visitor - Red (850 x 1 hour) - 1 hour"`. The first
  matching option is used. If nothing matches, the error lists the options.

- The `operator` is matched against the operators listed on MiPermit, ignoring
  case and extra spaces. An exact name is preferred; otherwise part of a name
  is accepted if only one operator contains it. If the name is ambiguous or
  not found, the error lists the candidates.

- Spaces in `registration` are ignored and it is uppercased, so `bd51 smr`
  and `BD51SMR` are treated the same.

- The setup screens and action descriptions are available in English and
  Welsh (Cymraeg). The responses, including error messages, are in English.


## Development

The tests run against a real Home Assistant, using Home Assistant's official
`pytest-homeassistant` package, and need Python 3.14.2 or newer.
`requirements_test.txt` pins the oldest supported Home Assistant (keep it in
step with `homeassistant` in `hacs.json`). CI also runs the tests against the
latest release on every push and weekly. The tests for the JavaScript that runs in
MiPermit's pages also need [Node.js](https://nodejs.org/), and the permit
scraper tests need its Temporal API (Node 26 or newer, or Node 24 run with
`--harmony-temporal`, which the tests add automatically); they're skipped
without them.

```sh
python3.14 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest
```

- `tests/test_config_flow.py`: the setup flow, unique IDs, and setup/unload.
- `tests/test_activate.py`: `activate_permit` error handling, time limits and
  locking, with the browser steps stubbed out.
- `tests/test_cdp_session.py`: the Browserless/CDP connection, against a fake
  Browserless server.
- `tests/test_page_scripts.py`: the in-page JavaScript, run in Node against a
  fake MiPermit page.
- `tests/test_translations.py`: every translation has the same strings as
  English, and English names every action and field.

None of the tests contact MiPermit or need Browserless.

Code is linted and formatted with [ruff](https://docs.astral.sh/ruff/), using
Home Assistant core's rule set (`[tool.ruff]` in `pyproject.toml`). CI checks
both:

```sh
.venv/bin/pip install -r requirements_lint.txt
.venv/bin/ruff check --fix .
.venv/bin/ruff format .
```
