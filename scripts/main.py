"""Start the factory API and its configured worker."""
import logging
import uvicorn
from core.config import ApiConfig, DatabaseConfig
from core.operator_auth import OperatorAuthConfig


class ApiServer:
    def __init__(self, config=None):
        self.config = config if config is not None else ApiConfig()

    def run(self):
        if self.config.print_startup_token and not self.config.local_development:
            token = OperatorAuthConfig.bootstrap_local_token()
            if token is not None:
                print(f"SMELT operator token: {token}", flush=True)
        application = "ui_backend.bridge:app"
        shutdown_timeout = None
        if self.config.factory_worker:
            from core.docker_rpc import DockerRpcConfig
            from core.factory_worker import FactoryWorker
            from ui_backend.bridge import create_app

            agent = DockerRpcConfig()
            if agent.provider and agent.model:
                agent.credentials()
                database_path = DatabaseConfig().database_path
                worker = FactoryWorker(database_path, agent)
                application = create_app(
                    database_path, api_config=self.config, scheduler_client=worker.scheduler.client,
                    worker_notify=worker.notify, worker_status=worker.status, lifecycle=worker,
                )
                scheduler = worker.scheduler.config
                shutdown_timeout = scheduler.shutdown_grace + scheduler.cleanup_wait + 5
            else:
                logging.getLogger(__name__).warning("Set SMELT_PROVIDER and SMELT_MODEL to enable task processing")
        uvicorn.run(application, host=self.config.host, port=self.config.port,
                    proxy_headers=False, access_log=False,
                    ssl_certfile=self.config.tls_cert_file, ssl_keyfile=self.config.tls_key_file,
                    **({"timeout_graceful_shutdown": shutdown_timeout} if shutdown_timeout is not None else {}))


def main():
    ApiServer().run()


if __name__ == "__main__":
    main()
