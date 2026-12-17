# Run Kionga: the local stack from sibling checkouts, a single VM, or Kubernetes.
.PHONY: workspace workspace-pull test local local-up local-start local-build-up local-rebuild local-down local-status local-logs \
        ide-up ide-agents-up ide-down langflow-up langflow-down public-up public-down kind-up k8s-tools test-e2e-kind \
        test-load test-stress smoke preflight first-model sandbox-runtime-install sandbox-runtime-verify \
        k8s-prerequisites support-bundle test-e2e-runtime

COMPOSE := bash scripts/container.sh compose -f compose.yaml

workspace:                 ## clone every component beside this repo
	bash scripts/workspace.sh

workspace-pull:            ## fast-forward clean component checkouts
	bash scripts/workspace.sh --pull

test:                      ## deploy gate tests (compose wiring, Helm chart, VM installer)
	python -m pytest -q tests

local: local-up

local-up:                  ## start; restart a stuck engine, move busy ports, pull/build only what is missing (SECRETS=openbao: secrets from the bundled OpenBao)
	bash scripts/local-up.sh $(if $(SECRETS),--secrets $(SECRETS))

local-start:               ## start cached images only (no downloads or builds)
	KIONGA_BUILD_MODE=never bash scripts/local-up.sh

local-build-up:            ## like local-up, and also rebuild images whose sources changed
	KIONGA_BUILD_MODE=auto bash scripts/local-up.sh

local-rebuild:
	KIONGA_BUILD_MODE=auto KIONGA_REBUILD=1 bash scripts/local-up.sh

local-down:
	$(COMPOSE) down

local-status:
	$(COMPOSE) ps --all

local-logs:
	$(COMPOSE) logs --tail 100

ide-up:
	$(COMPOSE) --profile ide up -d ide

ide-agents-up:
	KIONGA_IDE_AGENTS=true $(COMPOSE) --profile ide up -d --build ide

ide-down:
	$(COMPOSE) --profile ide stop ide

langflow-up:                ## start the optional Langflow canvas and scoped API helper
	$(COMPOSE) --profile langflow up -d --build gateway langflow langflow-sidecar

langflow-down:              ## stop Langflow but keep its flow data volume
	$(COMPOSE) --profile langflow stop langflow-sidecar langflow

sso-reload:                ## re-render Dex after changing KIONGA_*_CLIENT_ID/SECRET in .env (the login page follows)
	$(COMPOSE) up -d --force-recreate --wait dex

preflight:                 ## check the running Compose training stack before submitting
	bash scripts/demo-smoke.sh --preflight

first-model:               ## train, verify runner output and serve a fresh Compose model
	bash scripts/demo-smoke.sh --first-model

smoke:                     ## end-to-end smoke test against a running stack
	bash scripts/demo-smoke.sh

sandbox-runtime-install:   ## optional, Linux host, as root: install gVisor (runsc) and register it with Docker
	bash scripts/install-runsc.sh

sandbox-runtime-verify:    ## start a container and confirm it ran under gVisor
	bash scripts/check-sandbox-runtime.sh

public-up:                 ## single VM with released images (DEPLOYMENT=/etc/kionga/deployment.json)
	bash public-up.sh "$(DEPLOYMENT)"

public-down:
	python3 vm/up.py "$(DEPLOYMENT)" --stop

k8s-tools:                 ## pinned kind and helm in .tools.nosync/bin
	bash scripts/bootstrap-k8s-tools.sh

kind-up:
	bash scripts/kind-up.sh

test-e2e-kind:
	bash scripts/e2e-kind.sh

k8s-prerequisites:         ## cert-manager, KEDA, KEDA HTTP add-on, KServe, OpenBao, ESO, Reloader (CONTEXT=kube-context, pinned in helm/prerequisites/versions.env)
	bash helm/prerequisites/install.sh $(if $(CONTEXT),--kube-context $(CONTEXT))

support-bundle:            ## redacted diagnostics tarball from a Kubernetes install (CONTEXT=kube-context)
	python3 scripts/support-bundle.py $(if $(CONTEXT),--context $(CONTEXT))

test-load:
	k6 run tests/load/gateway.js

test-stress:
	bash scripts/stress-test.sh
