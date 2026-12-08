"""Render template-base, a code stack (template-python, template-typescript) with an image, then
template-container, and check the projects that result. template-go, which has no template yet, is
checked through a stand-in for its answers file.

    uv run pytest -n auto         # every test (siblings: ../template-base, ../template-python, ...)
    uv run pytest -m docker       # also compose, kustomize and kubeconform, and actionlint, through Docker

Each render must pass its Definition of done's checks unchanged: `sh scripts/checks.sh` and the
stack's manifest check.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from conftest import BASE, MATRIX, render
from stacking import GIT, ROOT, checks, commit, copy, sh, stage


def run(project: Path, *cmd: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    return subprocess.run(cmd, cwd=project, capture_output=True, text=True, env=env)


def test_renders_once_per_variant(request: pytest.FixtureRequest, variant: str) -> None:
    """Under xdist, each variant's tests share one worker, so it renders once (conftest.py, --dist loadgroup)."""
    if os.environ.get("PYTEST_XDIST_WORKER") and request.config.getoption("dist") == "loadgroup":
        assert request.node.nodeid.endswith(f"@{variant}"), "xdist isn't grouping by variant"


def test_checks_pass(project: Path) -> None:
    result = checks(project)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines()[0] == "00-base OK"


def test_never_asks_others_questions() -> None:
    """One answer, one place: base's and the stack's answers are read, never asked (decision 0001)."""
    config = yaml.safe_load((ROOT / "copier.yml").read_text())
    # ask: false (the recorded copies) is never prompted.
    asked = {k for k, v in config.items()
             if not k.startswith("_") and v.get("when") is not False and v.get("ask") is not False}  # fmt: skip
    assert asked == {"multi_arch"}
    assert config["_answers_file"] == ".copier-answers.container.yml"
    assert config["_external_data"]["base"] == ".copier-answers.base.yml"


def test_files_by_name(project: Path, variant: str) -> None:
    """Only prefixed workflows, no slot, and the manifests the stack's `contrib` names."""
    workflows = {p.name for p in (project / ".github/workflows").glob("container-*")}
    assert workflows == {"container-build.yml", "container-cleanup.yml"}
    contrib = MATRIX[variant][1].get("contrib", [])
    assert (project / "contrib/docker/compose.yml").is_file() == ("docker" in contrib)
    assert (project / "contrib/k8s/kustomization.yaml").is_file() == ("k8s" in contrib)
    answers = yaml.safe_load((project / ".copier-answers.container.yml").read_text())
    assert answers["stack"] == MATRIX[variant][0]
    assert answers["stack_answers"]["kind"] == MATRIX[variant][1]["kind"]
    assert "base_answers" not in answers["stack_answers"]
    assert answers["base_answers"]["project_name"] == "demo"


def test_reads_the_stack(project: Path, variant: str) -> None:
    stack = MATRIX[variant][1]
    build = (project / ".github/workflows/container-build.yml").read_text()
    assert "IMAGE: ghcr.io/metalayerlab/demo" in build
    if stack["kind"] == "service":
        assert f"[[ port ]]" not in build and ":8080" in build
    if 3128 in stack.get("extra_ports", []):
        assert "3128" in (project / "contrib/docker/compose.yml").read_text()


def test_networkpolicy_scraper_allowance(project: Path, variant: str) -> None:
    """A python service's /metrics (template-python 0007) gets a commented scraper allowance; nothing is opened."""
    policy = project / "contrib/k8s/networkpolicy.yaml"
    if not policy.is_file():
        return
    text = policy.read_text()
    stack, answers = MATRIX[variant]
    assert ("# A Prometheus scraper" in text) == (stack == "python" and answers["kind"] == "service")
    assert len(yaml.safe_load(text)["spec"]["ingress"]) == 1


def test_release_follows_the_stack_by_name(project: Path) -> None:
    """The image builds after the stack's `Release` workflow, which never names this overlay."""
    build = yaml.safe_load((project / ".github/workflows/container-build.yml").read_text())
    assert build[True]["workflow_run"] == {"workflows": ["Release"], "types": ["completed"], "branches": ["main"]}
    releases = [p for p in (project / ".github/workflows").glob("*-release.yml")]
    assert len(releases) == 1 and yaml.safe_load(releases[0].read_text())["name"] == "Release"
    assert "workflows/container" not in releases[0].read_text()  # never calls it (a comment may name it)


def test_marked(project: Path) -> None:
    for name in ("container-build.yml", "container-cleanup.yml"):
        head = "\n".join((project / ".github/workflows" / name).read_text().splitlines()[:12])
        assert "Template-owned: template-container" in head


def test_manifests(project: Path) -> None:
    """The stack's manifest check validates this overlay's files (tools it lacks are skipped locally)."""
    result = run(project, "bash", "scripts/check-manifests.sh")
    assert result.returncode == 0 and "manifests OK" in result.stdout, result.stdout + result.stderr


# template-base decision 0009, section 4: the limit of a job that runs on pull requests, 15 minutes unless the
# project raises it with CI_TIMEOUT_MINUTES; a job that never does has a fixed limit.
LIMIT = "${{ fromJSON(vars.CI_TIMEOUT_MINUTES || '15') }}"
LIMITS = {"container-build.yml": {"resolve": LIMIT, "build": LIMIT}, "container-cleanup.yml": {"cleanup": 15}}


def owned_limits(project: Path) -> dict[str, set[str]]:
    """Every job of this overlay's rendered workflows has its limit in LIMITS, a fixed one under a comment
    saying why; returns the jobs seen, by file."""
    seen: dict[str, set[str]] = {}
    for path in sorted((project / ".github/workflows").glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        if "Template-owned: template-container" not in "\n".join(text.splitlines()[:12]):
            continue
        for job, spec in yaml.safe_load(text)["jobs"].items():
            limit = LIMITS[path.name][job]  # a new job needs an entry
            assert spec.get("timeout-minutes") == limit, (path.name, job)
            block = re.search(rf"^  {re.escape(job)}:\n(.*?)(?=^  \S|\Z)", text, re.MULTILINE | re.DOTALL)
            assert block, (path.name, job)
            comment = "" if limit == LIMIT else r"    #[^\n]*\n"
            line = rf"^{comment}    timeout-minutes: {re.escape(str(limit))}$"
            assert re.search(line, block.group(1), re.MULTILINE), (path.name, job)
            seen.setdefault(path.name, set()).add(job)
    return seen


def test_every_job_has_a_time_limit(project: Path) -> None:
    """Every job this overlay renders carries timeout-minutes: the variable form on each that runs on pull
    requests, a fitted fixed limit with a comment on each that never does."""
    assert owned_limits(project) == {name: set(jobs) for name, jobs in LIMITS.items()}


def cleanup_step(project: Path) -> dict:
    """The snok step's inputs; the action stays pinned by SHA."""
    text = (project / ".github/workflows/container-cleanup.yml").read_text()
    assert re.search(r"uses: snok/container-retention-policy@[0-9a-f]{40} # v", text)
    (step,) = yaml.safe_load(text)["jobs"]["cleanup"]["steps"]
    return step["with"]


def test_cleanup_account_for_an_organisation(project: Path) -> None:
    """An organisation's packages are /orgs/<owner>/packages: snok's `account` is its name (decision 0002)."""
    step = cleanup_step(project)
    assert step["account"] == "metalayerlab"
    assert step["token"] == "${{ secrets.PACKAGES_DELETE_TOKEN || secrets.GITHUB_TOKEN }}"


@pytest.mark.parametrize("owner_is_org", [False, True])
def test_cleanup_account_follows_owner_is_org(owner_is_org: bool, base_src: Path, stacks: dict, container_src: Path,
                                              tmp_path: Path) -> None:  # fmt: skip
    """A personal account's packages are /user/packages, so `account: user`; snok reads any other value as an
    organisation and gets a 404 (trackie, 2026-11-03). Before base v2.0.8 there's no owner_is_org: code_owners
    naming @owner means a personal account, as base's own default says."""
    if stacks["python"] is None:
        pytest.skip("template-python isn't checked out next to this repository")
    owner = "metalayerlab" if owner_is_org else "andronics"
    dst = tmp_path / "p"
    copy(base_src, dst, {**BASE, "github_owner": owner, "owner_is_org": owner_is_org})
    copy(stacks["python"], dst, {"kind": "cli", "container_image": True})
    copy(container_src, dst, {})
    expected = owner if owner_is_org else "user"
    step = cleanup_step(dst)
    assert step["account"] == expected
    assert step["token"] == "${{ secrets.PACKAGES_DELETE_TOKEN || secrets.GITHUB_TOKEN }}"
    assert step["image-names"] == "demo"
    text = (dst / ".github/workflows/container-cleanup.yml").read_text()
    assert "read:packages and delete:packages" in text
    # An older base: no owner_is_org recorded.
    answers = dst / ".copier-answers.base.yml"
    old = yaml.safe_load(answers.read_text())
    assert old.pop("owner_is_org") is owner_is_org
    answers.write_text(yaml.safe_dump(old))
    copy(container_src, dst, {}, overwrite=True)
    assert cleanup_step(dst)["account"] == expected


@pytest.mark.docker
def test_docker_checks(project: Path) -> None:
    cmds = [("docker", "run", "--rm", "-v", f"{project}:/repo", "-w", "/repo", "rhysd/actionlint:1.7.12", "-color")]
    if (project / "contrib/docker/compose.yml").is_file():
        cmds.append(("docker", "compose", "-f", "contrib/docker/compose.yml", "config", "--quiet"))
    if (project / "contrib/k8s").is_dir():
        cmds.append(("sh", "-c", "docker run --rm -v \"$PWD/contrib/k8s:/k8s\" registry.k8s.io/kubectl:v1.37.3 kustomize /k8s"
                     " | docker run --rm -i ghcr.io/yannh/kubeconform:v0.8.0 -strict -summary"))  # fmt: skip
    for cmd in cmds:
        result = run(project, *cmd)
        assert result.returncode == 0, f"{' '.join(cmd)}:\n{result.stdout}\n{result.stderr}"


@pytest.mark.parametrize(("case", "error"), [
    ("no base", "needs template-base first"),
    ("old base", "needs template-base v2.0.0 or later; this project has v1.0.0"),
    ("no stack", "needs a stack overlay first"),
    ("no image", "needs the stack answer container_image: true (template-python)"),
    ("two stacks", "found more than one stack overlay: python,typescript"),
])  # fmt: skip
def test_needs_base_and_a_stack(case: str, error: str, base_src: Path, stacks: dict, container_src: Path,
                                tmp_path: Path) -> None:  # fmt: skip
    """Base, then exactly one stack with an image, at the versions this overlay needs; otherwise the copy
    fails and says why."""
    dst = tmp_path / "p"
    python = stacks["python"]
    if python is None:
        pytest.skip("template-python isn't checked out next to this repository")
    if case == "old base":
        copy(stage(base_src, tmp_path / "old-base", tag="v1.0.0"), dst, BASE)
    elif case != "no base":
        copy(base_src, dst, BASE)
    if case == "no image":
        copy(python, dst, {"kind": "cli", "container_image": False})
    elif case == "two stacks":
        copy(python, dst, {"kind": "cli"})
        (dst / ".copier-answers.stack-typescript.yml").write_text("_commit: v1.0.0\n_src_path: x\n")
    with pytest.raises(Exception, match=re.escape(error)):
        copy(container_src, dst, {})


def go_answers(dst: Path, **answers: object) -> None:
    """A stand-in for template-go's `.copier-answers.stack-go.yml` (it has no template yet): its 0001's
    questions, no `puid_pgid`, and the recorded `base_answers` every stack keeps."""
    base = yaml.safe_load((dst / ".copier-answers.base.yml").read_text())
    data = {"_commit": "v1.0.0", "_src_path": "gh:andronics/template-go", "kind": "service",
            "module_path": "github.com/metalayerlab/demo", "go_version": "1.26", "port": 8080, "extra_ports": [],
            "health_path": "/healthz", "container_image": True, "contrib": ["docker", "k8s"],
            "timezone": "Europe/London", "integration_ci": False,
            "base_answers": {k: v for k, v in base.items() if k not in ("_commit", "_src_path")}, **answers}  # fmt: skip
    (dst / ".copier-answers.stack-go.yml").write_text(yaml.safe_dump(data, sort_keys=False))


@pytest.mark.parametrize("kind", ["service", "cli"])
def test_go_stack(kind: str, base_src: Path, container_src: Path, tmp_path: Path) -> None:
    """template-go is a supported stack: its answers are read, and its missing `puid_pgid` reads as false
    (its distroless image has no shell for the shim; template-go 0001)."""
    dst = tmp_path / "p"
    copy(base_src, dst, BASE)
    go_answers(dst, kind=kind, extra_ports=[3128])
    copy(container_src, dst, {})
    answers = yaml.safe_load((dst / ".copier-answers.container.yml").read_text())
    assert answers["stack"] == "go"
    assert answers["stack_answers"]["module_path"] == "github.com/metalayerlab/demo"
    assert "puid_pgid" not in answers["stack_answers"] and "base_answers" not in answers["stack_answers"]
    compose = (dst / "contrib/docker/compose.yml").read_text()
    assert "PUID" not in compose and "3128" in compose
    assert owned_limits(dst) == {name: set(jobs) for name, jobs in LIMITS.items()}
    build_text = (dst / ".github/workflows/container-build.yml").read_text()
    assert " docker/" not in build_text.split("-- Dockerfile .dockerignore")[1].splitlines()[0]
    build = yaml.safe_load(build_text)
    assert build[True]["workflow_run"] == {"workflows": ["Release"], "types": ["completed"], "branches": ["main"]}
    assert ("Smoke test (/healthz)" in build_text) == (kind == "service")
    deployment = yaml.safe_load((dst / "contrib/k8s/deployment.yaml").read_text())
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    assert container["args"] == ["serve"]
    assert {"name": "DEMO_CONFIG", "value": "/etc/demo/config.yaml"} in container["env"]
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert "# A Prometheus scraper" not in (dst / "contrib/k8s/networkpolicy.yaml").read_text()


def test_go_stack_needs_an_image(base_src: Path, container_src: Path, tmp_path: Path) -> None:
    dst = tmp_path / "p"
    copy(base_src, dst, BASE)
    go_answers(dst, container_image=False)
    with pytest.raises(Exception, match=re.escape("needs the stack answer container_image: true (template-go)")):
        copy(container_src, dst, {})


def test_update_keeps_the_stack_values(base_src: Path, stacks: dict, container_src: Path, tmp_path: Path) -> None:
    """`copier update` replays both versions without base's or the stack's answers file; the recorded
    copies keep the port, image and manifests intact, and a project edit survives."""
    project = render(base_src, stacks["python"], container_src, tmp_path / "p",
                     {"kind": "service", "container_image": True, "contrib": ["docker"], "port": 9090})  # fmt: skip
    compose = project / "contrib/docker/compose.yml"
    compose.write_text(compose.read_text() + "# a project edit\n")
    commit(project)
    newer = tmp_path / "newer"
    shutil.copytree(container_src, newer)
    cleanup = newer / "template/.github/workflows/container-cleanup.yml.jinja"
    cleanup.write_text(cleanup.read_text().replace("cut-off: 7d", "cut-off: 8d"))
    sh(*GIT, "commit", "-qam", "newer", cwd=newer)
    sh("git", "tag", "v1.0.1", cwd=newer)
    answers = project / ".copier-answers.container.yml"
    answers.write_text(answers.read_text().replace(str(container_src), str(newer)))
    commit(project)
    sh("uvx", "--from", "copier>=9.19,<10", "copier", "update", "-a", ".copier-answers.container.yml", "--trust",
       "--skip-tasks", "--defaults", "--conflict", "inline", "--vcs-ref", "v1.0.1", cwd=project)  # fmt: skip
    changed = sorted(line[3:] for line in sh("git", "status", "--porcelain", cwd=project).splitlines())
    assert changed == [".copier-answers.container.yml", ".github/workflows/container-cleanup.yml"]
    assert "cut-off: 8d" in (project / ".github/workflows/container-cleanup.yml").read_text()
    assert "9090" in compose.read_text() and "# a project edit" in compose.read_text()
    assert "<<<<<<<" not in sh("git", "diff", cwd=project)


def test_stack_answer_change_reaches_the_manifests(base_src: Path, stacks: dict, container_src: Path,
                                                    tmp_path: Path) -> None:  # fmt: skip
    """The stack's `port` changes (an update with -d), then this overlay updates: the validator finds its
    recorded copy stale, rereads the stack's answers, and compose publishes the new port."""
    project = render(base_src, stacks["python"], container_src, tmp_path / "p",
                     {"kind": "service", "container_image": True, "contrib": ["docker"], "port": 9090})  # fmt: skip
    sh("uvx", "--from", "copier>=9.19,<10", "copier", "update", "-a", ".copier-answers.stack-python.yml", "--trust",
       "--skip-tasks", "--defaults", "--conflict", "inline", "--vcs-ref", "v1.0.0", "-d", "port=9191",
       cwd=project)  # fmt: skip
    commit(project)
    newer = tmp_path / "newer"
    shutil.copytree(container_src, newer)
    cleanup = newer / "template/.github/workflows/container-cleanup.yml.jinja"
    cleanup.write_text(cleanup.read_text().replace("cut-off: 7d", "cut-off: 8d"))
    sh(*GIT, "commit", "-qam", "newer", cwd=newer)
    sh("git", "tag", "v1.0.1", cwd=newer)
    answers = project / ".copier-answers.container.yml"
    answers.write_text(answers.read_text().replace(str(container_src), str(newer)))
    commit(project)
    sh("uvx", "--from", "copier>=9.19,<10", "copier", "update", "-a", ".copier-answers.container.yml", "--trust",
       "--skip-tasks", "--defaults", "--conflict", "inline", "--vcs-ref", "v1.0.1", cwd=project)  # fmt: skip
    assert "9191" in (project / "contrib/docker/compose.yml").read_text()
    assert yaml.safe_load(answers.read_text())["stack_answers"]["port"] == 9191
    assert "<<<<<<<" not in sh("git", "diff", cwd=project)


# Outside the Basic Multilingual Plane (💡), CJK, a quote and a backslash: `tojson` wrote the emoji
# as a surrogate pair, which YAML reads back as two characters.
UNICODE = 'Ideas 💡 in 漢字, with a "quote" and a back\\slash'


def test_unicode_description(base_src: Path, stacks: dict, container_src: Path, tmp_path: Path) -> None:
    """Any Unicode in base's description renders: the recorded base answers match base's file (no
    "stale" error), and the project passes its checks and the stack's manifest check."""
    project = render(base_src, stacks["python"], container_src, tmp_path / "demo",
                     {"kind": "service", "container_image": True, "contrib": ["docker", "k8s"]},
                     base={"description": UNICODE})  # fmt: skip
    answers = yaml.safe_load((project / ".copier-answers.container.yml").read_text())
    assert answers["base_answers"]["description"] == UNICODE
    assert answers["stack_answers"]["contrib"] == ["docker", "k8s"]
    result = checks(project)
    assert result.returncode == 0, result.stdout + result.stderr
    result = run(project, "bash", "scripts/check-manifests.sh")
    assert result.returncode == 0 and "manifests OK" in result.stdout, result.stdout + result.stderr


# The smoke test's health gate (container-build.yml, "Smoke test"): the rendered step runs here under bash
# against a fake `docker` and `curl`, so each way a container can end is checked without a daemon. What the
# fake `docker inspect` reports comes from the scenario: a list of "<state> <health status>" polls, the
# last repeating, or "none" for an image with no HEALTHCHECK.
FAKE_DOCKER = r"""#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_DIR/calls"
case "$1" in
  run) ;;
  logs) echo "CONTAINER LOGS" ;;
  rm) ;;
  inspect)
    case "$3" in
      *'{{json .State.Health}}'*) cat "$FAKE_DIR/health.json" ;;
      *'{{if .State.Health}}'*) [ "$(head -n1 "$FAKE_DIR/polls")" = none ] || echo "$(head -n1 "$FAKE_DIR/polls" | cut -d' ' -f2)" ;;
      *)
        n=$(($(cat "$FAKE_DIR/n" 2>/dev/null || echo 0) + 1)); echo "$n" > "$FAKE_DIR/n"
        sed -n "${n}p" "$FAKE_DIR/polls" | grep . || tail -n1 "$FAKE_DIR/polls" ;;
    esac ;;
esac
"""
FAKE_CURL = r"""#!/usr/bin/env bash
echo "curl $*" >> "$FAKE_DIR/calls"
[ -e "$FAKE_DIR/curl-down" ] && exit 22
echo '<html><body><div id="root"></div></body></html>'
"""
LAST_CHECK = json.dumps({"Status": "unhealthy", "FailingStreak": 3,
                         "Log": [{"ExitCode": 0, "Output": "old"}, {"ExitCode": 1, "Output": "connection refused"}]})  # fmt: skip

# name: (polls, curl is down, exit code, text in the output, text that must not be)
SMOKE = {
    "healthy after a wait": (["running starting"] * 3 + ["running healthy"], False, 0, "✓ healthy", "::error::"),
    "no HEALTHCHECK": (["none"], False, 0, "no HEALTHCHECK: not waiting", "Last health check"),
    "unhealthy": (["running starting", "running unhealthy"], False, 1,
                  "::error::the HEALTHCHECK says unhealthy, not healthy, within 120s", "✓ healthy"),
    "stuck starting": (["running starting"], False, 1, "the HEALTHCHECK says starting, not healthy", "✓ healthy"),
    "stopped": (["running starting", "exited starting"], False, 1,
                "::error::the container stopped (exited) before it reported healthy", "✓ healthy"),
    "never answers": (["running healthy"], True, 1, "::error::no answer on", "✓ healthy"),
}  # fmt: skip


def smoke_script(project: Path) -> str:
    """The rendered smoke test step's script."""
    steps = yaml.safe_load((project / ".github/workflows/container-build.yml").read_text())["jobs"]["build"]["steps"]
    (step,) = [s for s in steps if s.get("name", "").startswith("Smoke test")]
    return step["run"]


def run_smoke(
    project: Path, tmp_path: Path, polls: list[str], curl_down: bool
) -> tuple[subprocess.CompletedProcess[str], str]:
    """The step under `bash -eo pipefail` (as GitHub runs it) with fake docker, curl and sleep first on PATH;
    returns the result and the calls the fakes recorded."""
    fake, bin_dir = tmp_path / "fake", tmp_path / "bin"
    fake.mkdir()
    bin_dir.mkdir()
    (fake / "polls").write_text("\n".join(polls) + "\n")
    (fake / "health.json").write_text(LAST_CHECK)
    if curl_down:
        (fake / "curl-down").touch()
    for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL), ("sleep", "#!/bin/sh\n")):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    script = tmp_path / "smoke.sh"
    script.write_text(smoke_script(project))
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FAKE_DIR": str(fake)}
    result = subprocess.run(
        ["bash", "-eo", "pipefail", str(script)], capture_output=True, text=True, env=env, timeout=60
    )
    return result, (fake / "calls").read_text()


@pytest.mark.skipif(shutil.which("jq") is None, reason="jq isn't installed (GitHub's runners have it)")
@pytest.mark.parametrize("case", SMOKE)
def test_smoke_waits_for_healthy(case: str, project: Path, variant: str, tmp_path: Path) -> None:
    """The smoke test gates on Docker's own health status: it passes on healthy (after a wait), skips the wait for
    an image with no HEALTHCHECK, and fails, with the last health check and the container's logs, on unhealthy,
    on a status still starting after 120 polls, on a stopped container and on an endpoint that never answers."""
    if MATRIX[variant][1]["kind"] == "cli":
        pytest.skip("a cli image has no smoke test")
    polls, curl_down, code, present, absent = SMOKE[case]
    result, calls = run_smoke(project, tmp_path, polls, curl_down)
    out = result.stdout + result.stderr
    assert result.returncode == code, out
    assert present in out, out
    assert absent not in out, out
    # The container starts with a one-second start interval and, once done, is removed on success only.
    assert re.search(
        r"^docker run -d --name smoke --health-start-interval=1s -p 127\.0\.0\.1:\d+:\d+ smoke:ci$", calls, re.MULTILINE
    ), calls
    assert ("docker rm -f smoke" in calls) == (code == 0), calls
    assert ("docker logs smoke" in calls) == (code != 0), calls
    polled = calls.count("{{.State.Status}}")
    if case == "no HEALTHCHECK":
        assert polled == 0, calls
    elif case == "never answers":
        assert polled == 0 and calls.count("curl ") == 30, calls  # fails before it looks at the health
    elif case == "stuck starting":
        assert polled == 120, calls
    elif case == "unhealthy":
        assert "Last health check:\nexit code 1\nconnection refused" in out, out
        assert "CONTAINER LOGS" in out and polled == 2, out
    elif case == "stopped":
        assert polled == 2, calls
    else:
        assert polled == 4, calls


def test_smoke_has_one_health_gate(project: Path, variant: str) -> None:
    """Only a service or a web image is smoke-tested, and its step reads Docker's health status, not a second
    probe: the endpoint check stays, ahead of the gate."""
    build = (project / ".github/workflows/container-build.yml").read_text()
    if MATRIX[variant][1]["kind"] == "cli":
        assert "Smoke test" not in build
        return
    script = smoke_script(project)
    assert script.index("curl -fsS") < script.index("docker inspect") < script.index('echo "✓ healthy"')
    assert "--health-start-interval=1s" in script
