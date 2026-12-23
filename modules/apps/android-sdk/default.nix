{
  lib,
  config,
  pkgs,
  inputs,
  username,
  constants,
  ...
}:
let
  cfg = config.apps.android-sdk;
  hostSystem = pkgs.stdenv.hostPlatform.system;
  inherit (constants) isLinux isDarwin homeDir;

  androidSdk = inputs.android-nixpkgs.sdk.${hostSystem} (
    sdkPkgs:
    with sdkPkgs;
    [
      # Version 23 bootstraps the Android CLI at runtime.
      cmdline-tools-22-0
      platform-tools
      emulator
    ]
    ++ lib.optionals isLinux [
      build-tools-34-0-0
      platforms-android-34
    ]
    ++ lib.optionals isDarwin [
      system-images-android-36-google-apis-arm64-v8a
    ]
  );

  # T3 Code looks up avdmanager under latest and can launch the emulator
  # without the shell's ANDROID_HOME. Keep both paths on the same pinned SDK.
  darwinSdk = pkgs.symlinkJoin {
    name = "android-sdk-darwin";
    paths = [ "${androidSdk}/share/android-sdk" ];
    nativeBuildInputs = [ pkgs.makeWrapper ];
    postBuild = ''
      ln -s 22.0 "$out/cmdline-tools/latest"
      unlink "$out/emulator/emulator"
      makeWrapper ${androidSdk}/share/android-sdk/emulator/emulator "$out/emulator/emulator" \
        --set ANDROID_HOME "${androidSdk}/share/android-sdk" \
        --set ANDROID_SDK_ROOT "${androidSdk}/share/android-sdk"
    '';
  };
in
{
  options.apps.android-sdk = {
    enable = lib.mkEnableOption "Enable Android SDK";
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      (lib.optionalAttrs isLinux {
        environment.systemPackages = [
          androidSdk
          pkgs.android-tools
          pkgs.apksigner
          pkgs.glib
        ];

        environment.sessionVariables = {
          ANDROID_HOME = "${homeDir}/Android/Sdk";
          ANDROID_SDK_ROOT = "${homeDir}/Android/Sdk";
          CAPACITOR_ANDROID_STUDIO_PATH = "${pkgs.android-studio}/bin/android-studio";
          # Let Vulkan discover the active NixOS driver. Pinning an ICD filename
          # here breaks desktop apps when the generated driver filename changes.
          ANDROID_EMULATOR_USE_SYSTEM_LIBS = "1";
          LD_LIBRARY_PATH = "${pkgs.libglvnd}/lib:/run/opengl-driver/lib:/run/opengl-driver-32/lib";
          __GL_THREADED_OPTIMIZATIONS = "0"; # emulator was unusable, not its pretty good
        };

        nixpkgs.config.android_sdk.accept_license = true;
      })
      (lib.optionalAttrs isDarwin {
        # GUI apps like T3 Code discover the SDK here without a login shell.
        home-manager.users.${username}.home.file."Library/Android/sdk".source = darwinSdk;
        environment.systemPackages = [
          (lib.lowPrio androidSdk)
          # T3 Code streams the emulator display through libx264.
          pkgs.ffmpeg-headless
        ];

        environment.variables = {
          ANDROID_HOME = "${homeDir}/Library/Android/sdk";
          ANDROID_SDK_ROOT = "${homeDir}/Library/Android/sdk";
          CAPACITOR_ANDROID_STUDIO_PATH = lib.mkIf config.apps.android-studio.enable "/Applications/Android Studio.app/Contents/MacOS/studio";
        };
      })
    ]
  );
}
