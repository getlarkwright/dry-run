"""The lab copy: containerlab deploys a fresh "acme-dc" for every rehearsal and destroys it after.

Every command is an argument list (no shell). Node names come from the lab's own inventory, never
straight from a ticket.
"""
import json
import pathlib
import subprocess

LAB_DIR = pathlib.Path(__file__).resolve().parent.parent.parent / "lab" / "acme-dc"


class LabError(RuntimeError):
    """The lab itself failed (not the change): deploy, exec or convergence trouble."""


class ContainerLab:
    def __init__(self, lab_dir: pathlib.Path = LAB_DIR, sudo: bool = True,
                 containerlab: str = "containerlab", docker: str = "docker"):
        self.lab_dir = pathlib.Path(lab_dir)
        self.topology = self.lab_dir / "topology.clab.yml"
        self.inventory = json.loads((self.lab_dir / "inventory.json").read_text())
        self.name = "acme-dc"
        self.nodes = set(self.inventory["routers"]) | set(self.inventory["hosts"])
        self._sudo = ["sudo", "-n"] if sudo else []
        self._clab, self._docker = containerlab, docker

    def _run_split(self, argv: list[str], timeout: float) -> tuple[int, str, str]:
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return 124, "", f"timed out after {timeout:.0f}s"
        return p.returncode, p.stdout or "", p.stderr or ""

    def _run(self, argv: list[str], timeout: float) -> tuple[int, str]:
        code, out, err = self._run_split(argv, timeout)
        return code, out + err

    def deploy(self) -> None:
        code, out = self._run([*self._sudo, self._clab, "deploy", "-t", str(self.topology),
                               "--reconfigure"], timeout=300)
        if code != 0:
            raise LabError(f"lab deploy failed: {out[-500:]}")

    def destroy(self) -> None:
        self._run([*self._sudo, self._clab, "destroy", "-t", str(self.topology), "--cleanup"],
                  timeout=180)

    def exec(self, node: str, argv: list[str], timeout: float = 20) -> tuple[int, str]:
        code, out, err = self.exec_split(node, argv, timeout)
        return code, out + err

    def exec_split(self, node: str, argv: list[str], timeout: float = 20) -> tuple[int, str, str]:
        """Like exec, with stdout and stderr kept apart."""
        if node not in self.nodes:
            raise LabError(f"{node} is not a node in this lab")
        return self._run_split([self._docker, "exec", f"clab-{self.name}-{node}", *argv], timeout)

    def versions(self) -> dict:
        """What the receipt records about the lab: tool versions and the FRR build."""
        out = {}
        code, text = self._run([self._clab, "version"], timeout=20)
        out["containerlab"] = next((l.split(":", 1)[1].strip() for l in text.splitlines()
                                    if l.strip().startswith("version")), "unknown")
        code, text = self.exec(self.inventory["routers"][0], ["vtysh", "-c", "show version"])
        out["frr"] = text.splitlines()[0].strip() if code == 0 and text else "unknown"
        return out
