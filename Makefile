SHELL := /bin/bash
.DEFAULT_GOAL := help

COMPOSE := docker compose
MONITOR := $(COMPOSE) exec -T monitor /opt/monitor/bin/python -m monitor
CONNECT := $(COMPOSE) run --rm --no-deps -T connect
HERMES := $(COMPOSE) --profile hermes
CONFIG_SOURCE ?=
ARGS ?=
NAME ?=
FILE ?=
export AWS_PROFILE SSH_KEY

.PHONY: help credentials config up down restart status events logs \
	connectors connect disconnect \
	definitions draft try publish stop mcp \
	deploy server server-connect server-disconnect mcp-server server-logs server-start server-stop server-ssh \
	hermes-configure hermes-up hermes-down hermes-status hermes-login \
	hermes-chat hermes-shell test check format dev

help:
	@printf '%s\n' \
	  'On your computer:' \
	  '  make up AWS_PROFILE=YOUR_PROFILE           Start the monitor in the background' \
	  '  make status | events | logs                See how it is doing (ARGS="--level bad")' \
	  '  make restart                               Use your changed settings.yaml' \
	  '  make down                                  Stop it and keep its data' \
	  '  make credentials AWS_PROFILE=YOUR_PROFILE  Renew its AWS sign-in' \
	  'What it may read:' \
	  '  make connectors                            List them, and what uses them' \
	  '  make connect NAME=aws FILE=aws.yaml        Add or change one' \
	  '  make disconnect NAME=aws                   Delete one that nothing uses' \
	  'What to monitor:' \
	  '  make definitions                           List them' \
	  '  make draft NAME=orders FILE=orders.yaml    Save and check a draft' \
	  '  make try NAME=orders ARGS="--last 6h"      See what it would have said' \
	  '  make publish NAME=orders                   Make it live' \
	  '  make stop NAME=orders                      Stop following it' \
	  '  make mcp | mcp-server                      For an AI app to do all of this' \
	  'On the EC2 server (add AWS_PROFILE=... SSH_KEY=...):' \
	  '  make deploy                                Install or update the monitor' \
	  '  make server ARGS="status"                  Run a monitor command there' \
	  '  make server-connect NAME=... FILE=...      Add or change a connector there' \
	  '  make server-disconnect NAME=...            Delete one there' \
	  '  make server-logs | server-stop | server-start | server-ssh' \
	  'Development:' \
	  '  make test | check | format                 Run in disposable containers' \
	  '  make dev ARGS="python --version"           Run any command in one'

credentials:
	@deploy/credentials.sh

config:
	$(COMPOSE) run --rm --build --no-deps monitor settings

up: credentials config
	$(COMPOSE) up --build --detach --wait monitor

down:
	$(COMPOSE) down

restart: config
	$(COMPOSE) up --detach --force-recreate --wait monitor

status:
	@$(MONITOR) status

events:
	@$(MONITOR) events $(ARGS)

connectors:
	@$(MONITOR) connectors

# These two get a container of their own, which can change the connectors.
connect:
	@test -n "$(NAME)" -a -f "$(FILE)" || { echo 'Set NAME and FILE.' >&2; exit 1; }
	@mkdir -p .local/monitor/config
	@$(COMPOSE) build --quiet connect > /dev/null
	@$(CONNECT) connect "$(NAME)" < "$(FILE)"

disconnect:
	@test -n "$(NAME)" || { echo 'Set NAME.' >&2; exit 1; }
	@$(COMPOSE) build --quiet connect > /dev/null
	@$(CONNECT) disconnect "$(NAME)"

definitions:
	@$(MONITOR) definitions

draft:
	@test -n "$(NAME)" -a -f "$(FILE)" || { echo 'Set NAME and FILE.' >&2; exit 1; }
	@$(MONITOR) draft "$(NAME)" < "$(FILE)"

try publish stop:
	@test -n "$(NAME)" || { echo 'Set NAME.' >&2; exit 1; }
	@$(MONITOR) $@ "$(NAME)" $(ARGS)

# An AI app starts these two, and speaks MCP with them.
mcp:
	@$(MONITOR) mcp

mcp-server:
	@deploy/server.sh monitor mcp

logs:
	$(COMPOSE) logs --follow monitor

deploy:
	@deploy/server.sh deploy

server:
	@deploy/server.sh monitor $(or $(ARGS),status)

server-connect:
	@test -n "$(NAME)" -a -f "$(FILE)" || { echo 'Set NAME and FILE.' >&2; exit 1; }
	@deploy/server.sh connect "$(NAME)" < "$(FILE)"

server-disconnect:
	@test -n "$(NAME)" || { echo 'Set NAME.' >&2; exit 1; }
	@deploy/server.sh disconnect "$(NAME)"

server-logs:
	@deploy/server.sh logs

server-start:
	@deploy/server.sh start

server-stop:
	@deploy/server.sh stop

server-ssh:
	@deploy/server.sh ssh

# The optional agent keeps its older local container for now.
hermes-configure:
	@test -n "$(AWS_PROFILE)" || { echo 'Set AWS_PROFILE explicitly.' >&2; exit 1; }
	@bash investigator/runtime/local-setup.sh configure "$(AWS_PROFILE)" "$(CONFIG_SOURCE)"

hermes-up:
	@test -f .local/docker/investigator.json || { echo 'Run make hermes-configure AWS_PROFILE=YOUR_PROFILE first.' >&2; exit 1; }
	$(HERMES) up --build --force-recreate runtime

hermes-down:
	$(HERMES) stop runtime

hermes-status:
	$(HERMES) exec runtime labctl status

hermes-login:
	$(HERMES) exec runtime labctl login

hermes-chat:
	$(HERMES) exec runtime labctl chat $(ARGS)

hermes-shell:
	$(HERMES) exec runtime bash

test:
	$(COMPOSE) build test
	$(COMPOSE) run --rm --no-deps test python -m unittest discover -s . -t . -v $(ARGS)

check:
	$(COMPOSE) build test
	$(COMPOSE) run --rm --no-deps test python -m ruff format --no-cache --check .
	$(COMPOSE) run --rm --no-deps test python -m ruff check --no-cache .
	$(COMPOSE) run --rm --no-deps -e PYTHONPYCACHEPREFIX=/tmp/hermes-pycache test python -m compileall -q aws_access observations collector engine connectors readers nodes incidents tool_boundary monitor legacy_monitor investigator pipeline deploy evals tests

format:
	$(COMPOSE) build test
	$(COMPOSE) run --rm --no-deps --user "$$(id -u):$$(id -g)" --volume "$(CURDIR):/workspace" --workdir /workspace test python -m ruff format --no-cache .
	$(COMPOSE) run --rm --no-deps --user "$$(id -u):$$(id -g)" --volume "$(CURDIR):/workspace" --workdir /workspace test python -m ruff check --no-cache --fix .

dev:
	$(COMPOSE) build test
	$(COMPOSE) run --rm --no-deps test $(or $(ARGS),bash)
