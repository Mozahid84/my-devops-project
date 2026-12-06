"""Configuration module"""
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
import os


class Settings(BaseSettings):
    """Application settings (override any of them in .env)."""

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)

    # Application
    APP_NAME: str = "MySQL Replication Deployment API"
    VERSION: str = "1.0.0"
    DEBUG: bool = os.getenv("DEBUG", "False").lower() == "true"

    # MySQL configuration
    MYSQL_ROOT_PASSWORD: str = os.getenv("MYSQL_ROOT_PASSWORD", "MySQLStr0ng!Passw0rd")
    MYSQL_REPL_PASSWORD: str = os.getenv("MYSQL_REPL_PASSWORD", "ReplStr0ng!Passw0rd")
    MYSQL_VERSION: str = os.getenv("MYSQL_VERSION", "8.4.10")
    MYSQL_PORT: int = int(os.getenv("MYSQL_PORT", "3306"))

    # VMware NAT target addresses
    VM5_HOST: str = os.getenv("VM5_HOST", "192.168.70.133")
    VM6_HOST: str = os.getenv("VM6_HOST", "192.168.70.134")
    VM5_USER: str = os.getenv("VM5_USER", "devops")
    VM6_USER: str = os.getenv("VM6_USER", "devops")

    # SSH configuration (health.py checks these)
    SSH_PORT: int = int(os.getenv("SSH_PORT", "22"))
    SSH_KEY_PATH: str = os.getenv("SSH_KEY_PATH", "~/.ssh/id_rsa")
    SSH_PASSWORD: str = os.getenv("SSH_PASSWORD", "")
    SSH_TIMEOUT: int = int(os.getenv("SSH_TIMEOUT", "30"))

    # Seeding
    BACKUP_DIR: str = os.getenv("BACKUP_DIR", "/backup/xtrabackup")

    # Ansible configuration
    ANSIBLE_INVENTORY: str = os.getenv("ANSIBLE_INVENTORY", "./ansible/inventory/hosts.ini")
    ANSIBLE_PLAYBOOK_DIR: str = os.getenv("ANSIBLE_PLAYBOOK_DIR", "./ansible/playbooks")
    ANSIBLE_CMD: str = os.getenv("ANSIBLE_CMD", "ansible-playbook")
    ANSIBLE_VERBOSE: int = int(os.getenv("ANSIBLE_VERBOSE", "1"))
    ANSIBLE_PRIVATE_KEY_FILE: str = os.getenv("ANSIBLE_PRIVATE_KEY_FILE", "~/.ssh/id_rsa")

    # Logging
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    LOG_DIR: str = os.getenv("LOG_DIR", "./logs")

    # API
    API_TIMEOUT: int = int(os.getenv("API_TIMEOUT", "1800"))  # 30 min per playbook

    @field_validator("DEBUG", mode="before")
    @classmethod
    def parse_debug(cls, value):
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).lower() in {"1", "true", "yes", "on", "debug", "development"}


settings = Settings()
