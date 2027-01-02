{
  description = "TFactory — autonomous test generation + execution platform";

  inputs = {
    # nixpkgs-unstable has the versions of the image: python315 and nodejs_26
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    systems.url = "github:nix-systems/default";
  };

  outputs =
    { self
    , nixpkgs
    , systems
    , ...
    }:
    let
      forEachSystem = nixpkgs.lib.genAttrs (import systems);
      mkDevShell = system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          # A program, not a shell function, so that it also exists in a direnv shell.
          command = name: text: pkgs.writeShellScriptBin name ''
            set -e
            cd "$(git rev-parse --show-toplevel)"
            ${text}
          '';
          commands = [
            # Makes apps/backend/.venv with the packages of requirements.lock. Run it again after the lock changed.
            (command "bootstrap-venv" ''
              if [ ! -d apps/backend/.venv ]; then
                uv venv apps/backend/.venv --python ${pkgs.python315}/bin/python3.15
              elif ! grep -qs '^version.* = 3[.]15' apps/backend/.venv/pyvenv.cfg; then
                echo "apps/backend/.venv is not Python 3.15: remove it, then run bootstrap-venv again." >&2
                exit 1
              fi
              uv pip install --python apps/backend/.venv/bin/python --require-hashes -r requirements.lock
              uv pip install --python apps/backend/.venv/bin/python -r tests/requirements-test.txt -c requirements.lock
              echo "Done. Run tfactory-test to exercise the suite."
              version=$(sed -n 's/.*real_ladybug==\([^ ]*\) .*/\1/p' docker/base.Dockerfile)
              apps/backend/.venv/bin/python -c "from importlib.metadata import version as v; assert v('real_ladybug') == '$version'" 2>/dev/null ||
                echo "The graph memory needs real_ladybug $version: run ladybug-install."
            '')
            # real_ladybug has no ready-made Python 3.15 package, and building it takes 20 minutes:
            # take the one in the released image (x86-64 Linux), in the version of this commit.
            (command "ladybug-install" ''
              version=$(sed -n 's/.*real_ladybug==\([^ ]*\) .*/\1/p' docker/base.Dockerfile)
              if [ "$(uname -sm)" != "Linux x86_64" ]; then
                echo "No ready-made package for this computer. Build it (20 minutes, needs cmake and a C++ compiler):" >&2
                echo "  uv pip install --python apps/backend/.venv/bin/python real_ladybug==$version" >&2
                exit 1
              fi
              dir=$(mktemp -d)
              id=$(docker create --pull always ghcr.io/olafkfreund/tfactory:latest)
              trap 'docker rm "$id" >/dev/null; rm -r "$dir"' EXIT
              docker cp -q "$id:/opt/wheels/." "$dir"
              uv pip install --python apps/backend/.venv/bin/python --no-deps "$dir/real_ladybug-$version-"*.whl
            '')
            # Pytest files that need no SDK.
            (command "tfactory-test" ''
              if [ ! -x apps/backend/.venv/bin/pytest ]; then
                echo "venv missing: run bootstrap-venv." >&2
                exit 1
              fi
              PYTHONPATH=apps/backend exec apps/backend/.venv/bin/pytest -v "$@" \
                tests/test_test_plan_lane.py \
                tests/test_test_plan_subtask_fields.py \
                tests/test_snapshotter.py \
                tests/test_docker_runner.py \
                tests/test_lang_registry.py \
                tests/test_lane_dispatch.py \
                tests/test_planner_prompts.py
            '')
            (command "verify-fork" ''exec bash scripts/verify-fork.sh "$@"'')
          ];
        in
        pkgs.mkShell {
          name = "tfactory-dev";

          # ────────────────────────────────────────────────────────────
          # Build inputs (packages on PATH inside the shell)
          # ────────────────────────────────────────────────────────────
          packages = commands ++ (with pkgs; [
            # Languages
            python315
            nodejs_26

            # Python tooling — uv backs `bootstrap-venv`
            uv

            # Core dev tools
            git
            gh           # GitHub CLI
            just         # Justfile runner
            ripgrep      # used by scripts/verify-fork.sh
            jq           # JSON in shell scripts
            direnv       # auto-loading via .envrc

            # Container runtime — DockerRunner (Task 4) shells out to `docker`.
            # The daemon must be running on the host; this is the CLI shim.
            docker-client

            openssl # the host's own does not fit the libraries on LD_LIBRARY_PATH

          ]);

          # ────────────────────────────────────────────────────────────
          # Environment
          # ────────────────────────────────────────────────────────────
          # NOTE: env literals here don't undergo bash expansion. For values
          # that need $HOME / $PWD interpolation, set them in shellHook.
          env = {
            TFACTORY_PORTAL_PORT = "3102";
            # Off by default for deterministic tests; production sets to "1".
            TFACTORY_AUTO_PLAN = "0";
          };

          # ────────────────────────────────────────────────────────────
          # Shell hook — env vars + greeting
          # ────────────────────────────────────────────────────────────
          shellHook = ''
            export TFACTORY_ROOT="$PWD"
            # Workspace dir defaults to ~/.tfactory; user-overridable via .env.
            export TFACTORY_WORKSPACE_ROOT="''${TFACTORY_WORKSPACE_ROOT:-$HOME/.tfactory}"
            export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath [
              pkgs.stdenv.cc.cc.lib
              pkgs.zlib
              pkgs.libffi
              pkgs.openssl
            ]}:''${LD_LIBRARY_PATH:-}"

            echo ""
            echo "  TFactory devshell  ──────────────────────────────"
            echo "    python  : $(python --version 2>&1)"
            echo "    node    : $(node --version 2>&1)"
            echo "    uv      : $(uv --version 2>&1 | head -1)"
            echo "    docker  : $(docker --version 2>/dev/null || echo 'daemon not running')"
            echo "  ───────────────────────────────────────────────────"
            echo "  commands:   bootstrap-venv  ladybug-install  tfactory-test  verify-fork"
            echo "  ───────────────────────────────────────────────────"
            echo ""
          '';
        };
    in
    {
      devShells = forEachSystem (system: {
        default = mkDevShell system;
      });

      # `nix fmt` runs nixpkgs-fmt across the repo.
      formatter = forEachSystem (system:
        nixpkgs.legacyPackages.${system}.nixpkgs-fmt
      );
    };
}
