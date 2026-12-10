{
  description = "xron - persistent one-time job scheduler (POSIX sh + jq)";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAll = nixpkgs.lib.genAttrs systems;
      xron =
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        pkgs.stdenv.mkDerivation {
          pname = "xron";
          version = "1.0.0";
          src = ./.;
          nativeBuildInputs = [ pkgs.makeWrapper ];
          installPhase = ''
            install -Dm755 bin/xron $out/bin/xron
            wrapProgram $out/bin/xron --prefix PATH : ${
              pkgs.lib.makeBinPath [
                pkgs.jq
                pkgs.coreutils
                pkgs.gnugrep
                pkgs.gnused
                pkgs.gawk
                pkgs.findutils
                pkgs.util-linux
              ]
            }
          '';
          meta = {
            mainProgram = "xron";
            description = "Persistent one-time job scheduler (POSIX sh + jq)";
            license = pkgs.lib.licenses.mit;
            platforms = systems;
          };
        };
    in
    {
      packages = forAll (system: { xron = xron system; });
      checks = forAll (system: {
        xron-syntax = nixpkgs.legacyPackages.${system}.runCommand "xron-syntax" { } ''
          ${nixpkgs.legacyPackages.${system}.dash}/bin/dash -n ${./bin/xron}
          touch $out
        '';
      });
      defaultPackage = forAll (system: xron system);
    };
}
