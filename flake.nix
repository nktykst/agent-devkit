{
  description = "agent-devkit: 持ち運べる開発環境 (home-manager を単独で使う)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    home-manager = {
      url = "github:nix-community/home-manager";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    { nixpkgs, home-manager, ... }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      # ユーザー名とホームは repo に書かず、実行時の環境から取る (--impure が要る)
      user = builtins.getEnv "USER";
      homeDir = builtins.getEnv "HOME";
    in
    {
      homeConfigurations.default = home-manager.lib.homeManagerConfiguration {
        inherit pkgs;
        modules = [
          ./home
          {
            home.username =
              assert user != "";
              user;
            home.homeDirectory =
              assert homeDir != "";
              homeDir;
          }
        ];
      };

      checks.${system} = {
        shellcheck = pkgs.runCommand "shellcheck" { } ''
          export LANG=C.UTF-8 LOCALE_ARCHIVE=${pkgs.glibcLocales}/lib/locale/locale-archive
          ${pkgs.shellcheck}/bin/shellcheck -S warning ${./hooks/notify} ${./hooks/discord-send} ${./hooks/verify-gate} ${./hooks/hud-event} ${./bin/chat} ${./bin/hud} ${./bin/statusline} ${./bin/otel-headers} ${./install.sh}
          touch $out
        '';

        verify-gate =
          pkgs.runCommand "verify-gate-test"
            {
              nativeBuildInputs = [
                pkgs.bash
                pkgs.git
                pkgs.jq
                pkgs.just
                pkgs.coreutils
                pkgs.gnugrep
              ];
            }
            ''
              cp -r ${./hooks} hooks && cp -r ${./tests} tests
              bash tests/verify-gate.sh
              touch $out
            '';

        check-public =
          pkgs.runCommand "check-public-test"
            {
              nativeBuildInputs = [
                pkgs.bash
                pkgs.git
                pkgs.coreutils
              ];
            }
            ''
              cp -r ${./scripts} scripts && cp -r ${./.githooks} .githooks && cp -r ${./tests} tests
              bash tests/check-public.sh
              touch $out
            '';

        hud =
          pkgs.runCommand "hud-test"
            {
              nativeBuildInputs = [
                pkgs.bash
                pkgs.git
                pkgs.jq
                pkgs.coreutils
                pkgs.gnugrep
                pkgs.gawk
                pkgs.util-linux
                pkgs.procps
                pkgs.tmux
                pkgs.fd
              ];
            }
            ''
              cp -r ${./hooks} hooks && cp -r ${./bin} bin && cp -r ${./tests} tests && cp ${./install.sh} install.sh
              bash tests/hud.sh
              touch $out
            '';

        dashboard =
          pkgs.runCommand "dashboard-test"
            {
              nativeBuildInputs = [
                (pkgs.python3.withPackages (ps: [ ps.fastapi ps.uvicorn ps.httpx ]))
                pkgs.git
                pkgs.nodejs
              ];
            }
            ''
              cp -r ${./dashboard} dashboard && cp -r ${./tests} tests
              python -B -m unittest -v tests/test_dashboard.py tests/test_ingest.py tests/test_trace.py
              node --check dashboard/static/app.js
              touch $out
            '';

        preview =
          pkgs.runCommand "preview-test"
            {
              nativeBuildInputs = [
                pkgs.python3
                pkgs.git
                pkgs.caddy
              ];
            }
            ''
              cp -r ${./preview} preview && cp -r ${./tests} tests
              python -B -m unittest -v tests/test_preview.py
              touch $out
            '';

        chat =
          pkgs.runCommand "chat-test"
            {
              nativeBuildInputs = [
                pkgs.bash
                pkgs.jq
                pkgs.yq-go
                pkgs.coreutils
                pkgs.gnugrep
                pkgs.gnused
                pkgs.gawk
                pkgs.util-linux
                pkgs.tmux
                pkgs.git
                pkgs.findutils
              ];
            }
            ''
              cp -r ${./bin} bin && cp -r ${./tests} tests
              bash tests/chat.sh
              touch $out
            '';
      };
    };
}
