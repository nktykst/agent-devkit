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
        '';
      }
    ];
    extraConfig = ''
      set -g renumber-windows on
      set -g set-clipboard on
      set -ga terminal-overrides ",xterm-256color:RGB"
    '';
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
