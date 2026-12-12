{
  lib,
  stdenv,
  fetchurl,
  autoPatchelfHook,
  autoAddDriverRunpath,
  makeWrapper,
  openssl,
  vulkan-loader,
  openblas,
  alsa-lib,
  alsa-plugins,
  wayland,
  libxkbcommon,
  fontconfig,
  libxcb,
  libx11,
  libxcursor,
  libxi,
  pipewire,
  libva,
  symlinkJoin,
  curl,
  wl-clipboard,
  wtype,
  ffmpeg-headless,
}:
let
  version = "3.8.1";
  packaging = "https://raw.githubusercontent.com/anomalyco/hex/v${version}/packaging";
  desktop = fetchurl {
    url = "${packaging}/anomaly.hex.desktop";
    hash = "sha256-6uPNFfwpWiljiZdeJMD9KcLMZXFdGEqwjmMjKSf2H98=";
  };
  icon = fetchurl {
    url = "${packaging}/linux/icons/hicolor/256x256/apps/anomaly.hex.png";
    hash = "sha256-xnFTRlINr12ZF2DTsgFtAU5IMp/DGve2IegHqJXfIZQ=";
  };
  alsaPlugins = symlinkJoin {
    name = "hex-alsa-plugins";
    paths = [
      "${pipewire}/lib/alsa-lib"
      "${alsa-plugins}/lib/alsa-lib"
    ];
  };
in
stdenv.mkDerivation {
  pname = "hex";
  inherit version;
  src = fetchurl {
    url = "https://github.com/anomalyco/hex/releases/download/v${version}/hex-${version}-linux-x64";
    hash = "sha256-lfi1AGkb6QjJ5QHyuiDMh13r1ymr2fdLqyqkV8ssx+U=";
  };
  dontUnpack = true;
  nativeBuildInputs = [
    autoPatchelfHook
    autoAddDriverRunpath
    makeWrapper
  ];
  buildInputs = [
    stdenv.cc.cc.lib
    openssl
    vulkan-loader
    alsa-lib
    libxkbcommon
  ];
  # Hex loads the display, overlay and capture backends with dlopen.
  runtimeDependencies = map lib.getLib [
    openblas
    wayland
    fontconfig
    libxcb
    libx11
    libxcursor
    libxi
    pipewire
    libva
  ];
  installPhase = ''
    runHook preInstall
    install -Dm755 "$src" "$out/bin/hex"
    install -Dm644 ${icon} "$out/share/icons/hicolor/256x256/apps/anomaly.hex.png"
    install -Dm644 ${desktop} "$out/share/applications/anomaly.hex.desktop"
    substituteInPlace "$out/share/applications/anomaly.hex.desktop" \
      --replace-fail '@HEX_BIN@' "$out/bin/hex"
    wrapProgram "$out/bin/hex" \
      --set ALSA_PLUGIN_DIR ${alsaPlugins} \
      --prefix PATH : ${
        lib.makeBinPath [
          curl
          wl-clipboard
          wtype
          ffmpeg-headless
        ]
      }
    runHook postInstall
  '';
  meta = {
    mainProgram = "hex";
    platforms = [ "x86_64-linux" ];
    license = lib.licenses.mit;
  };
}
