"""Verify the native HTTPS console with real Chrome and container inference."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time

from core.config import PROJECT_ROOT
from core.database import DatabaseClient
from core.gatekeeper import GitClient
from scripts.check_operator_api import OperatorApiCheck, OperatorApiCheckConfig


class BrowserCheck(OperatorApiCheck):
    def environment(self, **options):
        environment = super().environment(**options)
        environment.update(SIFH_REPO_PATH=str(self.root / "parent"), SIFH_HOST_ID="browser-demonstration",
            SIFH_PROVIDER="ollama_gpu_1080ti_tailscale", SIFH_MODEL="gemma4:12b",
            SIFH_MODEL_BASE_URL="http://100.120.42.82:11434/v1",
            SIFH_MODEL_CREDENTIAL_NAME="SIFH_LOCAL_MODEL_KEY", SIFH_LOCAL_MODEL_KEY="sifh-local-unauthenticated",
            SIFH_REFLECTION_ENABLED="false", SIFH_SCHEDULER_POLL="0.1", SIFH_SHUTDOWN_GRACE="0.2",
            SIFH_CHECK_COMMANDS=json.dumps([["python", "-c", "from pathlib import Path; assert Path('value.txt').read_text() == 'verified\\n'"]]),
            SIFH_GOAL_POLICIES=json.dumps({"answer-42": {"kind": "text", "expected": "42", "max_iterations": 3, "timeout": 240}}))
        if self.evaluation:
            environment["SIFH_EVALUATION_DIRECTORY"] = self.evaluation
        return environment

    @contextmanager
    def server(self, phase, **options):
        with (self.root / "server-browser.log").open("w") as output:
            process = subprocess.Popen([sys.executable, "-m", "scripts.run_host"], cwd=PROJECT_ROOT,
                env=self.environment(), stdout=output, stderr=subprocess.STDOUT)
            try:
                self.wait(lambda: process.poll() is not None or self.healthy(), 30)
                if process.poll() is not None:
                    raise RuntimeError("Native host exited during startup; inspect retained log")
                yield
            finally:
                process.terminate()
                try:
                    process.wait(45)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(5)

    def healthy(self):
        try:
            return self.client.request("GET", "/healthz")[0] == 200
        except Exception:
            return False

    @staticmethod
    def wait(predicate, seconds=30):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.2)
        raise TimeoutError("Browser verification deadline exceeded")

    def element(self, identifier):
        return self.browser.find_element("id", identifier)

    def click(self, identifier):
        def attempt():
            try:
                element = self.element(identifier)
                if not element.is_enabled() or not element.is_displayed():
                    return False
                self.browser.execute_script("arguments[0].scrollIntoView({block:'center'})", element)
                element.click()
                return True
            except Exception:
                return False
        self.wait(attempt)

    def text(self, identifier, value):
        element = self.element(identifier)
        element.clear()
        element.send_keys(value)

    def login(self, token):
        self.text("operator-token", token)
        self.click("connect")
        self.wait(lambda: self.element("console").is_displayed())
        if self.element("operator-token").get_attribute("value"):
            raise RuntimeError("Credential input was not cleared")

    def submit(self, title, description):
        self.text("task-title", title)
        self.text("task-description", description)
        previous = self.element("detail-id").text
        self.click("submit-task")
        self.wait(lambda: self.element("detail-id").text not in ("", previous))
        return self.element("detail-id").text

    def run(self, evaluation=None):
        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service
        self.evaluation = evaluation
        self.prepare_tls()
        git = GitClient(self.root / "parent", create=True)
        (git.root / "value.txt").write_text("baseline\n")
        git.repo.index.add(["value.txt"])
        git.repo.index.commit("Disposable browser baseline")
        git.repo.close()
        for name in ("selenium", "urllib3"):
            logging.getLogger(name).setLevel(logging.WARNING)
        options = webdriver.ChromeOptions()
        options.binary_location = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1920,1080")
        options.add_argument("--user-data-dir=" + str(self.root / "chrome-private"))
        options.set_capability("acceptInsecureCerts", True)
        options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
        os.environ["SE_CACHE_PATH"] = str(self.root / "selenium-cache")
        self.browser = None
        try:
            with self.server("browser"):
                self.browser = webdriver.Chrome(options=options, service=Service(log_output=subprocess.DEVNULL))
                self.browser.get(self.client.base_url)
                self.login(self.admin)
                self.wait(lambda: self.element("mode").text == "PAUSED")
                goal = self.submit("Browser verified /goal", '/goal answer-42 Return only raw JSON without markdown. On the first iteration return exactly {"success":true,"summary":"41","file_changes":[],"commit_message":""}. On any later iteration return exactly {"success":true,"summary":"42","file_changes":[],"commit_message":""}.')
                self.text("chat-message", "The host verifier owns completion; preserve both iterations.")
                self.click("send-message")
                self.wait(lambda: "host verifier" in self.element("messages").text)
                self.click("vote-up")
                self.click("select-next")
                self.click("scheduler-resume")
                self.wait(lambda: "RUNNING" in self.element("sessions").text, 60)
                self.wait(lambda: self.element("detail-status").text in ("CLOSED", "FAILED"), 300)
                if self.element("detail-status").text != "CLOSED" or "VERIFIED" not in self.element("goal-state").text:
                    raise RuntimeError("Live browser goal was not host verified")
                self.browser.save_screenshot(str(self.root / "goal-completed.png"))
                self.click("scheduler-pause")
                self.wait(lambda: self.element("mode").text == "PAUSED")
                source = self.submit("Browser verified source", 'Return only this exact raw JSON, without markdown: {"success":true,"summary":"Verified replacement","file_changes":[{"filename":"value.txt","content":"verified\\n"}],"commit_message":"Verify browser source replacement"}')
                self.click("select-next")
                self.click("scheduler-resume")
                self.wait(lambda: self.element("detail-status").text in ("CLOSED", "FAILED"), 240)
                if self.element("detail-status").text != "CLOSED":
                    raise RuntimeError("Browser source proposal failed")
                self.wait(lambda: bool(self.browser.find_elements("css selector", "#reviews details")))
                self.browser.find_element("css selector", "#reviews summary").click()
                self.wait(lambda: "Committed" in self.element("reviews").text and "+verified" in self.element("reviews").text)
                self.browser.save_screenshot(str(self.root / "verified-source.png"))
                self.click("scheduler-pause")
                self.wait(lambda: self.element("mode").text == "PAUSED")
                interrupted = self.submit("Browser interruption and retry", 'Return only this exact raw JSON, without markdown: {"success":true,"summary":"42","file_changes":[],"commit_message":""}')
                self.click("select-next")
                self.click("scheduler-resume")
                self.wait(lambda: "RUNNING" in self.element("sessions").text, 60)
                self.click("scheduler-stop")
                self.wait(lambda: self.element("worker-status").text == "Worker is stopped", 60)
                def recover():
                    buttons = self.browser.find_elements("css selector", ".recover-session")
                    return buttons and buttons[0].is_enabled()
                self.wait(recover)
                button = self.browser.find_element("css selector", ".recover-session")
                self.browser.execute_script("arguments[0].scrollIntoView({block:'center'})", button)
                button.click()
                self.wait(lambda: self.element("detail-status").text == "FAILED")
                self.click("retry-issue")
                self.wait(lambda: self.element("detail-status").text == "WAITING")
                self.click("scheduler-resume")
                self.wait(lambda: self.element("detail-status").text in ("CLOSED", "FAILED"), 240)
                if self.element("detail-status").text != "CLOSED":
                    raise RuntimeError("Browser retry failed; inspect retained evidence")
                self.browser.save_screenshot(str(self.root / "recovered-retry.png"))
                if self.evaluation and "REGRESSION" not in self.element("strategies").text:
                    raise RuntimeError("Diagnostic strategy evaluation was not displayed")
                self.click("scheduler-pause")
                injection = '<img src=x onerror="window.sifhInjected=true">'
                report = self.submit(injection, "Literal browser report input")
                if self.browser.execute_script("return Boolean(window.sifhInjected)"):
                    raise RuntimeError("Untrusted report executed script")
                self.click("disconnect")
                self.login(self.viewer)
                for identifier in ("submit-task", "scheduler-resume", "select-next"):
                    if self.element(identifier).is_enabled():
                        raise RuntimeError("Read-only browser enabled a mutation")
                if self.browser.execute_script("return localStorage.length + sessionStorage.length") or self.browser.get_cookies():
                    raise RuntimeError("Browser credentials persisted outside tab memory")
                errors = [row for row in self.browser.get_log("browser") if row["level"] == "SEVERE" and "favicon" not in row["message"]]
                if errors:
                    raise RuntimeError("Browser console contains errors")
                evidence = {"goal_issue": goal, "source_issue": source, "interrupted_issue": interrupted, "literal_report": report,
                    "transport": "HTTPS; disposable self-signed certificate explicitly accepted by fixture Chrome only",
                    "browser": self.browser.capabilities["browserVersion"], "viewer_mutations_disabled": True,
                    "credential_storage_empty": True, "console_errors": errors,
                    "state": self.client.request("GET", "/api/state", self.viewer)[1]}
                for filename in ("core/host_runtime.py", "ui_backend/bridge.py", "ui_frontend/site/app.js"):
                    evidence.setdefault("source_hashes", {})[filename] = hashlib.sha256((PROJECT_ROOT / filename).read_bytes()).hexdigest()
                encoded = json.dumps(evidence, indent=2)
                if any(secret in encoded for secret in (self.admin, self.viewer)):
                    raise RuntimeError("Credential appeared in evidence")
                (self.root / "evidence.json").write_text(encoded)
        finally:
            if self.browser is not None:
                self.browser.save_screenshot(str(self.root / "last-screen.png"))
                self.browser.quit()
            for log in self.root.glob("server-*.log"):
                if any(secret in log.read_text() for secret in (self.admin, self.viewer)):
                    raise RuntimeError("Credential appeared in server output")
        rows = self.verify_children()
        print(json.dumps({"directory": str(self.root), "browser_workflow": "passed", "children": len(rows)}))

    def verify_children(self):
        with DatabaseClient(self.database_path).connect() as connection:
            rows = [dict(row) for row in connection.execute("SELECT * FROM execution_children")]
        daemon = subprocess.run(["docker", "info", "--format", "{{.ID}}"], capture_output=True,
                                timeout=10, check=True).stdout.decode().strip()
        for row in rows:
            identity = json.loads(row["identity"])
            if row["state"] != "STOPPED" or identity.get("daemon") != daemon or not identity.get("container_id"):
                raise RuntimeError("Child cleanup evidence is incomplete or belongs to another daemon")
            for key in ("container_id", "name"):
                result = subprocess.run(["docker", "ps", "-aq", "--no-trunc", "--filter",
                    ("id=" + identity[key]) if key == "container_id" else "name=^/" + identity[key] + "$"],
                    capture_output=True, timeout=10, check=True)
                if result.stdout.strip():
                    raise RuntimeError("Recorded child remains present on its daemon")
            row["current_absence_verified"] = True
        (self.root / "children.json").write_text(json.dumps(rows, indent=2))
        return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    parser.add_argument("--evaluation")
    parser.add_argument("--verify-children-only", action="store_true")
    args = parser.parse_args()
    check = BrowserCheck(OperatorApiCheckConfig(args.directory))
    if args.verify_children_only:
        print(json.dumps({"children_proven_absent": len(check.verify_children())}))
    else:
        check.run(args.evaluation)
