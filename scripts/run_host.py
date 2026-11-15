"""Run the operator console and supervised worker on the Docker host."""
import uvicorn

from core.host_runtime import HostRuntimeClient


def main():
    runtime = HostRuntimeClient()
    config = runtime.config.api
    uvicorn.run(runtime.application(), host=config.host, port=config.port, proxy_headers=False, access_log=False,
                ssl_certfile=config.tls_cert_file, ssl_keyfile=config.tls_key_file,
                timeout_graceful_shutdown=runtime.config.scheduler.shutdown_grace + runtime.config.scheduler.cleanup_wait + 5)


if __name__ == "__main__":
    main()
