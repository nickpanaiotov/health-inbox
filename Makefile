# Development helpers. Everything runs with the Python standard library.
#
#   make test       run the test suite
#   make fake-ha    start the fake Home Assistant on port 8123
#   make run        run the app against the fake (UI on http://localhost:8099)
#   make run-real   run the app against the real Home Assistant from .env
#   make image      build the container for this machine's architecture
#   make run-image  run that container against the fake (UI on http://localhost:8099)
#   make shortcut   write the iPhone shortcut file again (see shortcut/README.md)

PYTHON ?= python3
APP_DIR := health_inbox
LOCAL := $(CURDIR)/.local

.PHONY: test fake-ha run run-real image run-image shortcut

test:
	cd $(APP_DIR) && $(PYTHON) -m unittest

fake-ha:
	cd $(APP_DIR) && $(PYTHON) -m tests.fake_ha --port 8123

# The fake and the real Home Assistant get separate databases, so invented
# readings never mix with real ones.
run:
	cd $(APP_DIR) && HA_URL=http://127.0.0.1:8123 HA_TOKEN=fake-token \
		DB_PATH=$(LOCAL)/fake.db OPTIONS_PATH=tests/fixtures/options.json \
		HOST=127.0.0.1 $(PYTHON) -m app

# Reads HA_URL and HA_TOKEN from .env. Devices are chosen on the app's Devices
# page. Real readings end up in .local/health.db.
run-real:
	@test -f .env || { echo "Create .env from .env.example first."; exit 1; }
	cd $(APP_DIR) && set -a && . ../.env && set +a && \
		DB_PATH=$(LOCAL)/health.db OPTIONS_PATH=$(LOCAL)/options.json \
		HOST=127.0.0.1 $(PYTHON) -m app

image:
	docker build -t health-inbox:dev $(APP_DIR)

# The fake must listen on all interfaces for the container to reach it:
#   cd health_inbox && python3 -m tests.fake_ha --host 0.0.0.0 --port 8123
run-image: image
	mkdir -p $(LOCAL)/image-data
	cp $(APP_DIR)/tests/fixtures/options.json $(LOCAL)/image-data/options.json
	docker run --rm -p 127.0.0.1:8099:8099 --add-host host.docker.internal:host-gateway \
		-e HA_URL=http://host.docker.internal:8123 -e HA_TOKEN=fake-token -e ALLOWED_CLIENTS= \
		-v $(LOCAL)/image-data:/data health-inbox:dev

shortcut:
	$(PYTHON) shortcut/build.py
