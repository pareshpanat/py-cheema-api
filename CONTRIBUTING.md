See README for dev setup. Run: pip install -e ".[dev]" and pytest.

## Before a release

Run `python -m tools.release_check --require-all` on a machine with PostgreSQL, MySQL, Redis, RabbitMQ and MongoDB, and the
packages that talk to them. It runs the test suite, then checks the framework from outside: real servers and workers that
are killed, restarted and put under load, clients that leave, the `cheema` commands, and MCP over HTTP and stdio. Nothing
needs to be installed from this repository. Every line has to say `pass`. `python -m tools.release_check --help` lists the
options, and `tools/release_check/__main__.py` says how the servers are found and how to add a check.
