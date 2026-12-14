# Convenience wrapper so `nix-shell` also works from the repository root.
# The actual launcher environment lives next to launcher/Cargo.toml.
{ pkgs ? import <nixpkgs> {} }:
import ./launcher/shell.nix { inherit pkgs; }
