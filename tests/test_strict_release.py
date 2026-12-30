"""Run the actual release step shell blocks with small synthetic artifacts.
No real signing keys, networks, Nix builds, or GitHub publication.
"""
import json
import os
import pathlib
import subprocess
import tempfile
import textwrap
import unittest

WORKFLOW = pathlib.Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
MAC, LINUX = "darwin-arm64", "linux-amd64"
REQUESTED = [MAC, LINUX]
NAME, VERSION = "test-module", "0.2.0"


def block(name):
    text = WORKFLOW.read_text()
    prefix = "      - name: " if ("      - name: " + name + "\n") in text else "        name: "
    chunk = text.split(prefix + name + "\n", 1)[1]
    body = chunk.split("        run: |\n", 1)[1]
    lines = []
    for line in body.splitlines():
        if line and not line.startswith("          "):
            break
        lines.append(line)
    return textwrap.dedent("\n".join(lines)).replace(
        "${{ needs.setup.outputs.module_name }}", NAME
    ).replace("${{ needs.setup.outputs.version }}", VERSION)


def package(variants, **extra):
    return {"name": NAME, "version": VERSION,
            "main": {v: "lib.dylib" if v == MAC else "lib.so" for v in variants},
            "hashes": {"root": "a"*64, "variants": "b"*64,
                       **{"variants/" + v: ("c" if v == MAC else "d")*64 for v in variants}},
            **extra}


class StrictRelease(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        lgx = self.bin / "lgx"
        lgx.write_text("""#!/usr/bin/env python3
import json, pathlib, sys
a = sys.argv[1:]
if a[0] == "merge":
    inputs = [json.loads(pathlib.Path(p).read_text()) for p in a[1:a.index("-o")]]
    m = inputs[0]
    for v in inputs[1:]:
        m["main"].update(v["main"])
        m["hashes"].update(v["hashes"])
    pathlib.Path(a[a.index("-o")+1]).write_text(json.dumps(m))
else:
    m = json.loads(pathlib.Path(a[1]).read_text())
    if a[0] == "verify":
        sys.exit(int(m.get("invalid", False)))
    if a[0] == "signature":
        if m.get("signature_error"):
            sys.exit(1)
        print(json.dumps(m["sig"]) if "sig" in m else "", end="")
    elif a[0] == "manifest":
        print(json.dumps({k: v for k, v in m.items() if k not in ("sig", "signature_error", "invalid")}))
    else:
        sys.exit(1)
""")
        lgx.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        REQUIRE_ALL="true", REQUESTED=json.dumps(REQUESTED),
                        BUILD_RESULT="success", GITHUB_WORKSPACE=str(self.root),
                        GITHUB_OUTPUT=str(self.root/"output"),
                        RUNNER_TEMP=str(self.root), MODULE_NAME=NAME,
                        MODULE_VERSION=VERSION, EXPECTED_SIGNER="did:jwk:fixture",
                        LGX_PATH=str(self.root/f"{NAME}-{VERSION}.lgx"))
        for v in REQUESTED:
            self.put(v, package([v]))

    def path(self, variant):
        return self.root / "_per-variant" / f"lgx-{NAME}-{variant}" / f"{NAME}-{variant}.lgx"

    def put(self, variant, p):
        path = self.path(variant)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(p))

    def run_step(self, name, **env):
        return subprocess.run(["bash", "-c", block(name)], cwd=self.root,
                              env=dict(self.env, **env), capture_output=True, text=True)

    def accept(self, name, **env):
        result = self.run_step(name, **env)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)

    def reject(self, name, **env):
        result = self.run_step(name, **env)
        self.assertNotEqual(result.returncode, 0, result.stdout+result.stderr)

    def test_full_build_and_signer(self):
        self.accept("Merge per-variant .lgx files")
        self.accept("Require complete unsigned variant manifest")
        p = pathlib.Path(self.env["LGX_PATH"])
        m = json.loads(p.read_text())
        m["sig"] = {"did": self.env["EXPECTED_SIGNER"]}
        p.write_text(json.dumps(m))
        self.accept("Verify final release manifest and expected signer")

    def test_missing_artifact_and_legacy_partial_default(self):
        self.path(MAC).unlink()
        self.reject("Merge per-variant .lgx files")
        self.accept("Merge per-variant .lgx files", REQUIRE_ALL="false", BUILD_RESULT="failure")

    def test_unsuccessful_matrix_even_if_artifacts_present(self):
        for outcome in ("failure", "cancelled", "skipped"):
            self.reject("Merge per-variant .lgx files", BUILD_RESULT=outcome)

    def test_misplaced_or_extra_artifacts(self):
        original = self.path(MAC)
        moved = original.parent / "different.lgx"
        original.rename(moved)
        self.reject("Merge per-variant .lgx files")
        moved.rename(original)
        moved.write_bytes(original.read_bytes())
        self.reject("Merge per-variant .lgx files")

    def test_wrong_variant_or_signed_or_corrupt(self):
        for p in [package([LINUX]), package([MAC], invalid=True),
                  package([MAC], sig={"did": "wrong"}), package([MAC], signature_error=True),
                  dict(package([MAC]), name="other-module")]:
            self.put(MAC, p)
            self.reject("Merge per-variant .lgx files")

    def test_merge_leaf_mutation_and_missing_variant(self):
        self.accept("Merge per-variant .lgx files")
        p = pathlib.Path(self.env["LGX_PATH"])
        m = json.loads(p.read_text())
        m["hashes"]["variants/"+MAC] = "e"*64
        p.write_text(json.dumps(m))
        self.reject("Require complete unsigned variant manifest")
        p.write_text(json.dumps(package([MAC])))
        self.reject("Require complete unsigned variant manifest")

    def test_signing_wrong_signer_or_changed_manifest(self):
        self.accept("Merge per-variant .lgx files")
        self.accept("Require complete unsigned variant manifest")
        p = pathlib.Path(self.env["LGX_PATH"])
        m = json.loads(p.read_text())
        self.reject("Verify final release manifest and expected signer")
        m["sig"] = {"did": "did:jwk:wrong"}
        p.write_text(json.dumps(m))
        self.reject("Verify final release manifest and expected signer")
        m["sig"] = {"did": self.env["EXPECTED_SIGNER"]}
        m["hashes"]["variants/"+MAC] = "e"*64
        p.write_text(json.dumps(m))
        self.reject("Verify final release manifest and expected signer")

    def test_filter_rejects_missing_platform(self):
        nix = self.bin / "nix"
        nix.write_text("#!/bin/sh\nprintf '%s\\n' '[\"x86_64-linux\"]'\n")
        nix.chmod(0o755)
        self.reject("Keep only variants the module's flake exposes", MODULE_PATH=".")
        self.accept("Keep only variants the module's flake exposes", MODULE_PATH=".", REQUIRE_ALL="false")


if __name__ == "__main__":
    unittest.main()
