PYTHON ?= python
MSI_ARGS ?=

.PHONY: msi msi-help

## Build a self-contained MSI from the current source tree.
msi:
	$(PYTHON) installer/build_installer.py $(MSI_ARGS)

## Show the optional arguments accepted by the MSI builder.
msi-help:
	$(PYTHON) installer/build_installer.py --help
