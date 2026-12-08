PYTHON ?= python3
export PYTHONPATH := src

.PHONY: test demo bench fuzz serve clean

test:
	$(PYTHON) -m unittest discover -s tests -p "test_*.py" -v

demo:
	$(PYTHON) -m gas_valve_ticket.cli demo

bench:
	$(PYTHON) -m gas_valve_ticket.cli bench --items 600

fuzz:
	$(PYTHON) -m gas_valve_ticket.cli fuzz --seed 42 --iterations 40

serve:
	$(PYTHON) -m gas_valve_ticket.cli serve --host 127.0.0.1 --port 8000

clean:
	find src tests -name "__pycache__" -type d -exec rm -rf {} +
	find src tests -name "*.pyc" -delete
