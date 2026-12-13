# home-manager の設定。既存の dotfiles (.bashrc、.gitconfig) は管理しない。
# シェルには install.sh が .bashrc に足す 1 行から、下の bashrc を読み込ませる。
{ pkgs, ... }:
let
  # 非対話の ssh では home-manager の環境変数が読まれないので、mosh-server はこのラッパー経由で起動する。
  # Nix の glibc にはロケールのデータが無いため LOCALE_ARCHIVE を渡す。
  # Mac は LC_CTYPE=UTF-8 を送ってくることがあり、Linux では無効な値なので消す。
  mosh-server-devkit = pkgs.writeShellScriptBin "mosh-server-devkit" ''
    # mosh の `-- tmux ...` も Nix のツールで動くよう、PATH を通してから起動する
    export PATH="$HOME/.nix-profile/bin:$PATH"
    export LOCALE_ARCHIVE=${pkgs.glibcLocales}/lib/locale/locale-archive
    export LANG="''${LANG:-C.UTF-8}"
    if [ "''${LC_CTYPE:-}" = "UTF-8" ]; then unset LC_CTYPE; fi
    exec ${pkgs.mosh}/bin/mosh-server "$@"
  '';
  # Discord の webhook に送る共通の部品
  agent-devkit-discord-send = pkgs.writeShellApplication {
    name = "agent-devkit-discord-send";
    runtimeInputs = [ pkgs.jq pkgs.curl pkgs.coreutils pkgs.gnused ];
    text = builtins.readFile ../hooks/discord-send;
  };
  # Claude Code の Notification hook から Discord に通知する
  agent-devkit-notify = pkgs.writeShellApplication {
    name = "agent-devkit-notify";
    runtimeInputs = [ pkgs.jq pkgs.coreutils pkgs.git agent-devkit-discord-send ];
    text = builtins.readFile ../hooks/notify;
  };
  # Claude Code の Stop hook: just verify のゲート (§3.2)
  agent-devkit-verify-gate = pkgs.writeShellApplication {
    name = "agent-devkit-verify-gate";
    # jq の式は単一引用符の中に $ を書くので SC2016 を外す
    excludeShellChecks = [ "SC2016" ];
    runtimeInputs = [ pkgs.jq pkgs.coreutils pkgs.git pkgs.just agent-devkit-discord-send ];
    text = builtins.readFile ../hooks/verify-gate;
  };
  # tmux の HUD (設計書 §6.6): hook が状態を書き、statusline が使用率を書き、hud が読んで表示する
  agent-devkit-hud-event = pkgs.writeShellApplication {
    name = "agent-devkit-hud-event";
    runtimeInputs = [ pkgs.jq pkgs.coreutils pkgs.gawk pkgs.git pkgs.util-linux ];
    text = builtins.readFile ../hooks/hud-event;
  };
  agent-devkit-statusline = pkgs.writeShellApplication {
    name = "agent-devkit-statusline";
    runtimeInputs = [ pkgs.jq pkgs.coreutils pkgs.git ];
    text = builtins.readFile ../bin/statusline;
  };
  agent-devkit-hud = pkgs.writeShellApplication {
    name = "agent-devkit-hud";
    # fzf の --preview の中の $ は fzf が展開するので SC2016 を外す
    excludeShellChecks = [ "SC2016" ];
    runtimeInputs = [ pkgs.jq pkgs.coreutils pkgs.gawk pkgs.gnused pkgs.git pkgs.fzf pkgs.fd pkgs.tmux ];
    text = builtins.readFile ../bin/hud;
  };
  # 管制ダッシュボード (設計書 §6): hud と git と gh から集めて、読み取り専用の画面を出す
  dashboard-python = pkgs.python3.withPackages (ps: [ ps.fastapi ps.uvicorn ]);
  agent-devkit-dashboard = pkgs.writeShellApplication {
    name = "agent-devkit-dashboard";
    runtimeInputs = [ agent-devkit-hud pkgs.git pkgs.gh ];
    text = "exec ${dashboard-python}/bin/python -B ${../dashboard}/server.py";
  };
  # トークン量の受け口。画面が tailnet に出ていても、こちらは 127.0.0.1 だけにする
  agent-devkit-ingest = pkgs.writeShellApplication {
    name = "agent-devkit-ingest";
    runtimeInputs = [ pkgs.git ];
    text = "exec ${dashboard-python}/bin/python -B ${../dashboard}/ingest.py";
  };
  agent-devkit-otel-headers = pkgs.writeShellApplication {
    name = "agent-devkit-otel-headers";
    runtimeInputs = [ pkgs.jq ];
    text = builtins.readFile ../bin/otel-headers;
  };
  # 開発中の Web アプリを、tailnet の中のブラウザで開けるようにする (設計書 §3.2 の 5)。
  # docker と tailscale は、ホストのものを使う (PATH は足すだけで、置き換えない)
  agent-devkit-preview = pkgs.writeShellApplication {
    name = "agent-devkit-preview";
    runtimeInputs = [ pkgs.git pkgs.caddy ];
    text = ''exec ${pkgs.python3}/bin/python -B ${../preview}/preview.py "$@"'';
  };
  # Discord から話しかける Claude Code (Channels)。resurrect / continuum を読まない専用の tmux 設定で動かす
  agent-devkit-chat-tmux-conf = pkgs.writeText "agent-devkit-chat.tmux.conf" ''
    set -g mouse on
    set -g history-limit 50000
    set -g default-terminal tmux-256color
    set -sg escape-time 10
  '';
  agent-devkit-chat = pkgs.writeShellApplication {
    name = "agent-devkit-chat";
    runtimeInputs = [ pkgs.tmux pkgs.bun pkgs.coreutils pkgs.gnused pkgs.getent pkgs.util-linux pkgs.jq pkgs.yq-go pkgs.curl pkgs.gnugrep pkgs.gawk pkgs.git pkgs.findutils ];
    text = "export AGENT_DEVKIT_CHAT_TMUX_CONF=${agent-devkit-chat-tmux-conf}\n" + builtins.readFile ../bin/chat;
  };
in
{
  home.stateVersion = "25.11";
  targets.genericLinux.enable = true;
  # GPU は Nix のパッケージから使わない (機械学習は uv + システムの CUDA)。有効だと sudo の設定を求められる
  targets.genericLinux.gpu.enable = false;
  programs.home-manager.enable = true;

  home.packages = with pkgs; [
    mosh
    mosh-server-devkit
    agent-devkit-notify
    agent-devkit-verify-gate
    agent-devkit-discord-send
    agent-devkit-chat
    agent-devkit-hud
    agent-devkit-hud-event
    agent-devkit-statusline
    agent-devkit-dashboard
    agent-devkit-otel-headers
    agent-devkit-preview
    bun
    fzf
    neovim
    just
    lazygit
    ripgrep
    fd
    jq
    awscli2
  ];

  programs.direnv = {
    enable = true;
    nix-direnv.enable = true;
  };

  programs.tmux = {
    enable = true;
    mouse = true;
    escapeTime = 10;
    historyLimit = 50000;
    baseIndex = 1;
    terminal = "tmux-256color";
    plugins = with pkgs.tmuxPlugins; [
      {
        plugin = resurrect;
        extraConfig = "set -g @resurrect-capture-pane-contents 'on'";
      }
      {
        # 15 分ごとに保存し、tmux の起動時に復元する (夜の電源オフに備える)
        plugin = continuum;
        extraConfig = ''
          set -g @continuum-restore 'on'
          set -g @continuum-save-interval '15'
          # HUD: エージェントの数とプランの使用率 (agent-devkit-hud)。
          # continuum は status-right に保存の処理を足して動くので、continuum を読み込む前に設定する
          set -g status-interval 5
          set -g status-right-length 120
          set -g status-right "#(${agent-devkit-hud}/bin/agent-devkit-hud status) "
        '';
      }
    ];
    extraConfig = ''
      set -g renumber-windows on
      set -g set-clipboard on
      set -ga terminal-overrides ",xterm-256color:RGB"

      # prefix f: workspace のフォルダへ、prefix a: エージェントの pane へ
      bind f display-popup -E -w 80% -h 70% "${agent-devkit-hud}/bin/agent-devkit-hud open"
      bind a display-popup -E -w 80% -h 50% "${agent-devkit-hud}/bin/agent-devkit-hud agents"
    '';
  };

  # ボットのトークンを設定したときだけ動き、電源を入れると自動で起動する
  systemd.user.services.agent-devkit-chat = {
    Unit = {
      Description = "Claude Code session reachable from Discord (agent-devkit)";
      ConditionPathExists = "%h/.claude/channels/discord/.env";
      # home-manager switch で作業中の会話を切らない。新しい版は次に起動したときから使う
      X-SwitchMethod = "keep-old";
      # 起動に失敗し続けるときは 10 分に 5 回で止める
      StartLimitIntervalSec = 600;
      StartLimitBurst = 5;
    };
    Service = {
      Type = "forking";
      # start はこのユニットからだけ受け付ける (手で起動すると systemd の管理の外になるため)
      Environment = "AGENT_DEVKIT_CHAT_UNIT=1";
      ExecStart = "${agent-devkit-chat}/bin/agent-devkit-chat start";
      ExecStop = "${agent-devkit-chat}/bin/agent-devkit-chat stop";
      # 中のループが Ctrl-b x などで終わっても戻す
      Restart = "always";
      RestartSec = 30;
    };
    Install.WantedBy = [ "default.target" ];
  };

  # 127.0.0.1 だけで待ち受ける。tailnet へは tailscale serve で出す (README)
  systemd.user.services.agent-devkit-dashboard = {
    Unit.Description = "Read-only dashboard for agents and projects (agent-devkit)";
    Service = {
      ExecStart = "${agent-devkit-dashboard}/bin/agent-devkit-dashboard";
      Restart = "on-failure";
      RestartSec = 10;
    };
    Install.WantedBy = [ "default.target" ];
  };

  systemd.user.services.agent-devkit-ingest = {
    Unit = {
      Description = "Token usage receiver for the dashboard (agent-devkit)";
      ConditionPathExists = "%h/.secrets/dashboard-ingest"; # install.sh が作る
    };
    Service = {
      ExecStart = "${agent-devkit-ingest}/bin/agent-devkit-ingest";
      Restart = "on-failure";
      RestartSec = 10;
    };
    Install.WantedBy = [ "default.target" ];
  };

  # worktree が消えたプレビューを片付け、止まったものの公開をやめる
  systemd.user.services.agent-devkit-preview-gc = {
    Unit.Description = "Clean up previews of removed worktrees (agent-devkit)";
    Service = {
      Type = "oneshot";
      ExecStart = "${agent-devkit-preview}/bin/agent-devkit-preview gc";
      Environment = "PATH=/usr/local/bin:/usr/bin:/bin";
    };
  };
  systemd.user.timers.agent-devkit-preview-gc = {
    Unit.Description = "Clean up previews every 2 minutes (agent-devkit)";
    Timer = {
      OnStartupSec = "1min";
      OnUnitActiveSec = "2min";
    };
    Install.WantedBy = [ "timers.target" ];
  };
  home.file.".claude/skills/preview/SKILL.md".source = ../skills/preview/SKILL.md;

  # リポジトリや worktree の増減を 1 分おきに調べ、Discord のチャンネルに反映する (projects.toml の discord_auto)
  systemd.user.services.agent-devkit-chat-watch = {
    Unit = {
      Description = "Keep Discord channels in step with local repositories (agent-devkit)";
      ConditionPathExists = "%h/.claude/channels/discord/.env";
    };
    Service = {
      Type = "oneshot";
      ExecStart = "${agent-devkit-chat}/bin/agent-devkit-chat watch";
      TimeoutStartSec = 300;
      # 1 分ごとの「開始」「終了」で journal を埋めない。スクリプトの出力は残す
      SyslogLevel = "notice";
      LogLevelMax = "notice";
    };
  };
  systemd.user.timers.agent-devkit-chat-watch = {
    Unit.Description = "Check local repositories every minute (agent-devkit)";
    Timer = {
      OnCalendar = "minutely";
      AccuracySec = "10s";
    };
    Install.WantedBy = [ "timers.target" ];
  };

  # .bashrc から読み込むもの (install.sh が 1 行だけ足す)
  xdg.configFile."agent-devkit/bashrc".text = ''
    # agent-devkit (home-manager が生成)
    if [ -f "$HOME/.nix-profile/etc/profile.d/hm-session-vars.sh" ]; then
      . "$HOME/.nix-profile/etc/profile.d/hm-session-vars.sh"
    fi
    case ":$PATH:" in *":$HOME/.nix-profile/bin:"*) ;; *) PATH="$HOME/.nix-profile/bin:$PATH" ;; esac
    if [[ $- == *i* ]] && command -v direnv >/dev/null; then
      eval "$(direnv hook bash)"
    fi
  '';
}
