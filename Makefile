.PHONY: help up down logs shell migrate makemigrations superuser rebuild clean fe-install

COMPOSE := docker compose -f docker-compose.dev.yml

help:
	@echo "Available targets:"
	@echo "  make up              - Start all services"
	@echo "  make down            - Stop all services"
	@echo "  make logs            - Tail all logs"
	@echo "  make shell           - Open a Django shell"
	@echo "  make migrate         - Run migrations"
	@echo "  make makemigrations  - Create migrations"
	@echo "  make superuser       - Create a superuser"
	@echo "  make rebuild         - Rebuild images (after requirements.txt change)"
	@echo "  make clean           - Remove all volumes (DESTROYS DATA)"
	@echo "  make fe-install      - Install frontend deps (outside docker)"

up:
	$(COMPOSE) up -d

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f

shell:
	$(COMPOSE) exec web python manage.py shell

migrate:
	$(COMPOSE) exec web python manage.py migrate

makemigrations:
	$(COMPOSE) exec web python manage.py makemigrations

superuser:
	$(COMPOSE) exec web python manage.py createsuperuser

rebuild:
	$(COMPOSE) build --no-cache
	$(COMPOSE) up -d

clean:
	$(COMPOSE) down -v

fe-install:
	cd frontend && npm install
