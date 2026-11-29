"""Configuration module"""
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
import os


class Settings(BaseSettings):
    """Application settings"""

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)

    # Application
    APP_NAME: str = "Oracle Data Guard Deployment API"
    VERSION: str = "1.0.0"
    DEBUG: bool = os.getenv("DEBUG", "False").lower() == "true"

    # Oracle configuration
    ORACLE_PWD: str = os.getenv("ORACLE_PWD", "OracleStr0ng!Passw0rd")
    ORACLE_VERSION: str = os.getenv("ORACLE_VERSION", "19.3.0.0.0")
    DB_NAME: str = os.getenv("DB_NAME", "orcl")
    LISTENER_PORT: int = int(os.getenv("LISTENER_PORT", "1521"))

    # VMware NAT target addresses
    VM3_HOST: str = os.getenv("VM3_HOST", "192.168.70.131")
    VM4_HOST: str = os.getenv("VM4_HOST", "192.168.70.132")
    VM3_USER: str = os.getenv("VM3_USER", "devops")
    VM4_USER: str = os.getenv("VM4_USER", "devops")

    # SSH configuration
    SSH_PORT: int = int(os.getenv("SSH_PORT", "22"))
    SSH_KEY_PATH: str = os.getenv("SSH_KEY_PATH", "~/.ssh/id_rsa")
    SSH_PASSWORD: str = os.getenv("SSH_PASSWORD", "")  # read by routes/health.py (shared with the MSSQL service); key auth is the normal path
    SSH_TIMEOUT: int = int(os.getenv("SSH_TIMEOUT", "30"))

    # Software staging / relay
    LOCAL_SOFTWARE_DIR: str = os.getenv("LOCAL_SOFTWARE_DIR", "./software")
    LOCAL_CERT_RELAY_DIR: str = os.getenv("LOCAL_CERT_RELAY_DIR", "./backups/oracle_dg_relay")

    # Ansible configuration
    ANSIBLE_INVENTORY: str = os.getenv("ANSIBLE_INVENTORY", "./ansible/inventory/hosts.ini")
    ANSIBLE_PLAYBOOK_DIR: str = os.getenv("ANSIBLE_PLAYBOOK_DIR", "./ansible/playbooks")
    ANSIBLE_CMD: str = os.getenv("ANSIBLE_CMD", "ansible-playbook")
    ANSIBLE_VERBOSE: int = int(os.getenv("ANSIBLE_VERBOSE", "1"))
    ANSIBLE_PRIVATE_KEY_FILE: str = os.getenv("ANSIBLE_PRIVATE_KEY_FILE", "~/.ssh/id_rsa")

    # Logging
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    LOG_DIR: str = os.getenv("LOG_DIR", "./logs")

    # API -- Oracle installs run considerably longer than the MSSQL build
    API_TIMEOUT: int = int(os.getenv("API_TIMEOUT", "7200"))  # 2 hours

    @field_validator("DEBUG", mode="before")
    @classmethod
    def parse_debug(cls, value):
        """Handle common non-boolean DEBUG values from host environments."""
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).lower() in {"1", "true", "yes", "on", "debug", "development"}

settings = Settings()
