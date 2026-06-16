# Convenience targets for building, pushing and deploying the demo.
# Override REGISTRY / NAMESPACE / TAG as needed:
#   make images REGISTRY=quay.io/you TAG=v1

REGISTRY ?= quay.io/your-org
NAMESPACE ?= code-reviewer
TAG ?= latest
LISTENER_IMAGE ?= $(REGISTRY)/code-reviewer-listener:$(TAG)
WORKER_IMAGE ?= $(REGISTRY)/code-reviewer-worker:$(TAG)

.PHONY: images build-listener build-worker push deploy lint run-local test-webhook

images: build-listener build-worker

build-listener:
	docker build -t $(LISTENER_IMAGE) -f Dockerfile.listener .

build-worker:
	docker build -t $(WORKER_IMAGE) -f Dockerfile.worker .

push:
	docker push $(LISTENER_IMAGE)
	docker push $(WORKER_IMAGE)

# Render/validate the chart without applying it.
lint:
	helm lint chart
	helm template code-reviewer chart > /dev/null && echo "chart renders OK"

# Install/upgrade into the current oc project.
deploy:
	helm upgrade --install code-reviewer chart \
		--namespace $(NAMESPACE) --create-namespace \
		--set listener.image.repository=$(REGISTRY)/code-reviewer-listener \
		--set worker.image.repository=$(REGISTRY)/code-reviewer-worker \
		--set listener.image.tag=$(TAG) \
		--set worker.image.tag=$(TAG)

# Run the listener locally against your current kubeconfig.
run-local:
	WORKER_IMAGE=$(WORKER_IMAGE) python -m src.main

test-webhook:
	./scripts/test-webhook.sh
