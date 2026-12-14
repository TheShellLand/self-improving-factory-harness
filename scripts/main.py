"""Start the audit and issue API."""
import uvicorn
from core.config import ApiConfig
from core.operator_auth import OperatorAuthConfig


class ApiServer:
    def __init__(self, config=None):
        self.config = config if config is not None else ApiConfig()

    def run(self):
        if self.config.print_startup_token:
            token = OperatorAuthConfig.bootstrap_local_token()
            if token is not None:
                print(f"SMELT operator token: {token}", flush=True)
        uvicorn.run("ui_backend.bridge:app", host=self.config.host, port=self.config.port,
                    proxy_headers=False, access_log=False,
                    ssl_certfile=self.config.tls_cert_file, ssl_keyfile=self.config.tls_key_file)


def main():
    ApiServer().run()


if __name__ == "__main__":
    main()
