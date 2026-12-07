let
  pkgs = import <nixpkgs> { };
in
pkgs.mkShell {
  packages = [
    (pkgs.python3.withPackages (ps: [ ps.pytest ]))
    pkgs.libreoffice
  ];

  shellHook = ''
    echo "3GPP spec downloader dev shell"
    echo "run tests: python3 -m pytest"
  '';
}
