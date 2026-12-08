.PHONY: render lint check install
render:           ## regenerate manifests/ and platform/rendered/ from config.yaml
	python3 tools/gen.py
lint: render      ## offline cross-reference + HA-invariant checks
	python3 tools/lint.py
check: lint       ## + schema-validate with kubeconform if you have it
	@command -v kubeconform >/dev/null && kubeconform -strict -ignore-missing-schemas -summary manifests/ || echo "(kubeconform not installed - skipped schema check)"
install:          ## bootstrap platform + apps on an existing cluster
	./platform/scripts/install.sh
