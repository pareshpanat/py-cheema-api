# py-cheema-api Documentation

`py-cheema-api` API docs and usage guide. The published docs are at https://pycheemaapi.devconsole.org/

## Start Here

- [Complete API Reference](api-reference.md)
- [Tutorial](tutorial.md)
- [Advanced](advanced.md)
- [Security Recipes](security-recipes.md)
- [Sign-in security](login-security.md)
- [Logging and Caching](logging-and-caching.md)
- [Databases](databases.md)
- [Events across workers](events.md)
- [Actuator ops endpoints](actuator.md)
- [Profiles and config files](configuration.md)
- [Scheduled jobs](scheduling.md)
- [Retry, timeout and circuit breaker](resilience.md)
- [Feature flags](feature-flags.md)
- [Startup banner, hooks and commands](startup-and-commands.md)
- [Role and scope checks](access-control.md)
- [Audit events](audit.md)
- [Translations](translations.md)
- [Versioned SQL migrations](migrations.md)
- [Data and dashboards](data-and-dashboards.md)
- [Agent tools (MCP)](mcp.md)
- [Production mode and security helpers](production.md)
- [Deployment](deployment.md)
- [Why py-cheema-api](why-py-cheema-api.md)

## Quick Install

```bash
pip install py-cheema-api
```

## Quick Example

```python
from cheema import Cheema

app = Cheema(title="Example API", version="1.0.0")

@app.get("/ping")
async def ping():
    return {"ok": True}
```

## Built-in Docs Endpoints

- OpenAPI JSON: `/openapi.json`
- Swagger UI: `/docs`
- ReDoc: `/redoc`
