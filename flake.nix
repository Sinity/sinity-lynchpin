{
  description = "Local-first evidence and analysis platform for personal data exports and activity captures";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-24.11";
    # The separately pinned unstable set supplies Repomix, Python 3.14,
    # and the DuckDB CLI matching the Python runtime.
    # General workstation tools continue to use the stable package set.
    nixpkgsRepomix.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      self,
      nixpkgs,
      nixpkgsRepomix,
      flake-utils,
    }:
    flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = import nixpkgs {
          inherit system;
          config.allowUnfree = true;
        };
        repomixPkgs = import nixpkgsRepomix { inherit system; };
        # Package Python deps not in nixpkgs
        pythonPackagesBaseOverlay = final: prev: {
          cachew = prev.buildPythonPackage rec {
            pname = "cachew";
            version = "0.22.20251013";
            format = "pyproject";
            src = prev.fetchPypi {
              inherit pname version;
              sha256 = "sha256-1ddzhN7j5QHhZ5XEQY21LD89Zt0wxFse18Wh4UcWK2w=";
            };
            nativeBuildInputs = with prev; [
              hatchling
              hatch-vcs
            ];
            propagatedBuildInputs = with prev; [
              platformdirs
              sqlalchemy
              orjson
              typing-extensions
            ];
            doCheck = false;
          };

          mcp = prev.buildPythonPackage rec {
            pname = "mcp";
            version = "1.7.1";
            format = "wheel";
            src = pkgs.fetchurl {
              url = "https://files.pythonhosted.org/packages/ae/79/fe0e20c3358997a80911af51bad927b5ea2f343ef95ab092b19c9cc48b59/mcp-1.7.1-py3-none-any.whl";
              sha256 = "0yh563yrqvzr4y3py6bm3csa4nq8rrx6qhlmhi0h6vfvfy4i1rpp";
            };
            propagatedBuildInputs = with prev; [
              anyio
              httpx
              httpx-sse
              pydantic
              starlette
              sse-starlette
              pydantic-settings
              uvicorn
              python-multipart
            ];
            doCheck = false;
          };

          claude-agent-sdk = prev.buildPythonPackage rec {
            pname = "claude_agent_sdk";
            version = "0.1.48";
            pyproject = true;
            src = prev.fetchPypi {
              inherit pname version;
              sha256 = "sha256-7ilNPwKTbAuCYRn/vvz4jGdzHPjC0stxEczJf3Y0QnI=";
            };
            nativeBuildInputs = with prev; [ hatchling ];
            # mcp defined in the same overlay — must reference via final, not prev
            propagatedBuildInputs = [
              prev.anyio
              final.mcp
            ];
            doCheck = false;
          };
        };

        pythonPackagesPatchedOverlay =
          final: prev:
          let
            hmmlearn = prev.hmmlearn.overridePythonAttrs (_old: {
              # hmmlearn's current tests promote NumPy 2.5 deprecations to
              # errors across the matrix. Keep the runtime package while
              # upstream updates those assertions.
              #
              # recheck: when hmmlearn refreshes its NumPy 2.5 test suite.
              doCheck = false;
            });

          in
          (pythonPackagesBaseOverlay final prev)
          // {
            inherit hmmlearn;
          };

        # Development and deployment share Python and dependency corrections.
        python = repomixPkgs.python314.override {
          packageOverrides = pythonPackagesPatchedOverlay;
        };

        pythonEnv = python.withPackages (
          ps: with ps; [
            beautifulsoup4
            black
            ipython
            mypy
            types-pyyaml
            numpy
            rich
            scipy
            hmmlearn
            tqdm
            duckdb
            cachew
            lz4
            tiktoken
            typer
            claude-agent-sdk
            cryptography
            mcp
            polars
            pandas
            pyyaml
            tree-sitter
            tree-sitter-python
            tree-sitter-rust
            pytest
            pytest-timeout
            pytest-xdist
          ]
        );

        defaultDevPackages =
          (with pkgs; [
            pythonEnv
            repomixPkgs.duckdb
            sqlite
            git
            gh
            jq
            yq
            repomixPkgs.repomix
            ripgrep
            fd
            just
            py-spy
            ruff
            tokei
            haskellPackages.arbtt
          ])
          ++ (with pkgs; [
            gnumake
          ]);
        heavyAnalysisPackages = with pkgs; [
          cargo
          semgrep
          pip-audit
          cargo-machete
          cargo-geiger
          cargo-audit
        ];
        baseShellHook = profileName: ''
          export LYNCHPIN_DEV_PROFILE="${profileName}"
          export NIX_CONFIG="max-jobs = ''${LYNCHPIN_NIX_MAX_JOBS:-2}
          cores = ''${LYNCHPIN_NIX_CORES:-4}
          fallback = true"
          export PYTHONUSERBASE=$PWD/.pyuser
          export LYNCHPIN_REPO_ROOT="''${LYNCHPIN_REPO_ROOT:-$PWD}"
          export PYTHONPATH=$PWD
          export PATH="$PWD/tool:$PATH"
        '';
        mkLynchpinShell =
          profileName: packages:
          pkgs.mkShell {
            name = "sinity-lynchpin-${profileName}";
            inherit packages;

            shellHook = (baseShellHook profileName) + ''
              export LYNCHPIN_DEV_PYTHON="${pythonEnv.pythonVersion}"
              if [ "''${LYNCHPIN_MOTD_PRINTED:-0}" != "1" ] && [ -x "$PWD/tool/devshell-motd" ] && { [ -n "''${DIRENV_DIR:-}" ] || [ -t 1 ]; }; then
                "$PWD/tool/devshell-motd" >&2
              fi
              export LYNCHPIN_MOTD_PRINTED=1
            '';
          };
        lynchpinPackage = python.pkgs.buildPythonPackage {
          pname = "lynchpin";
          version = "0.1.0";
          pyproject = true;
          src = self;

          build-system = with python.pkgs; [
            setuptools
          ];

          dependencies = with python.pkgs; [
            beautifulsoup4
            cachew
            claude-agent-sdk
            cryptography
            duckdb
            hmmlearn
            mcp
            numpy
            polars
            pandas
            pyyaml
            rich
            scipy
            tiktoken
            typer
            lz4
            tree-sitter
            tree-sitter-python
            tree-sitter-rust
          ];

          pythonImportsCheck = [
            "lynchpin"
            "lynchpin.cli.current_state"
          ];
          # Import checks run without the workstation's /etc deployment files.
          LYNCHPIN_FILESYSTEM_LAYOUT = ./tests/fixtures/capture-layout.json;
          doCheck = false;
          dontCheckRuntimeDeps = true;

          meta = {
            description = "Lynchpin analysis/control-plane Python package";
            mainProgram = "python";
          };
        };

        lynchpinApiPython = python.withPackages (_: [ lynchpinPackage ]);
      in
      {
        formatter = pkgs.nixfmt-rfc-style;

        packages = {
          default = lynchpinPackage;
          lynchpin = lynchpinPackage;
          api-python = lynchpinApiPython;
        };

        devShells = {
          default = mkLynchpinShell "default" defaultDevPackages;
          heavy = mkLynchpinShell "heavy" (defaultDevPackages ++ heavyAnalysisPackages);
        };
      }
    );
}
