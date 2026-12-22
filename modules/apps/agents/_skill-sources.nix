# Upstream skills, pinned to reviewed commits of their official repositories.
#
# Skills run with agent permissions, so nothing here updates by itself. To
# update one, read the upstream diff since `rev`, then change `rev` and `hash`
# together. The `skills` CLI is only for trying a skill before pinning it.
{ fetchFromGitHub }:
let
  mattpocock = fetchFromGitHub {
    owner = "mattpocock";
    repo = "skills";
    rev = "6634aff3416b6cd9cc6ac825ab68349096ff35eb";
    hash = "sha256-4hKYMz0//J5qbnQK8kNRJ5Vf/4oVByDMbnRZwazRuGM=";
  };
  impeccable = fetchFromGitHub {
    owner = "pbakaus";
    repo = "impeccable";
    rev = "df119e726bdb4cb2d3a86a9c45b91eaaaabb5135";
    hash = "sha256-/LK+AjlXFmB3LTDKZdkRTQdPHUw4LcghV9M9NSNVU4I=";
  };
  cursor = fetchFromGitHub {
    owner = "cursor";
    repo = "plugins";
    rev = "559923e0c8236ab1ca43d0ccf56a634248053548";
    hash = "sha256-sKNVvwpkshA2eEkdvLKSmXxHT4DUhBHrYdxxxSjlPYA=";
  };
  cloudflare = fetchFromGitHub {
    owner = "cloudflare";
    repo = "skills";
    rev = "632f781b4a1f889050af7dbf70e83375135ba1ad";
    hash = "sha256-++FkCxzb9u3upAcR3PGt2Ial12xvjAn5JQ7yDwUA7ho=";
  };
  emilkowalski = fetchFromGitHub {
    owner = "emilkowalski";
    repo = "skills";
    rev = "82d613b20ae1ef6e8c1951232d8f8edabf784f95";
    hash = "sha256-STIhhfZKmn0X4rbX7gdbmL3+RnMH6yo54pQ7qQFZutE=";
  };
in
{
  code-review = "${mattpocock}/skills/engineering/code-review";
  diagnosing-bugs = "${mattpocock}/skills/engineering/diagnosing-bugs";
  pr = "${mattpocock}/skills/engineering/pr";
  writing-for-agents = "${mattpocock}/skills/productivity/writing-for-agents";
  impeccable = "${impeccable}/.agents/skills/impeccable";
  unslop = "${cursor}/pstack/skills/unslop";
  wrangler = "${cloudflare}/skills/wrangler";

  animate = "${emilkowalski}/skills/animate";
  animate-expo = "${emilkowalski}/skills/animate-expo";
  animation-performance = "${emilkowalski}/skills/animation-performance";
  animation-vocabulary = "${emilkowalski}/skills/animation-vocabulary";
  apple-design = "${emilkowalski}/skills/apple-design";
  ask-emil = "${emilkowalski}/skills/ask-emil";
  break-ui = "${emilkowalski}/skills/break-ui";
  choreograph = "${emilkowalski}/skills/choreograph";
  emil-design-eng = "${emilkowalski}/skills/emil-design-eng";
  find-animation-opportunities = "${emilkowalski}/skills/find-animation-opportunities";
  fix-layout-shift = "${emilkowalski}/skills/fix-layout-shift";
  gestures = "${emilkowalski}/skills/gestures";
  improve-animations = "${emilkowalski}/skills/improve-animations";
  interrupt-ui = "${emilkowalski}/skills/interrupt-ui";
  learn-taste = "${emilkowalski}/skills/learn-taste";
  mobile-native = "${emilkowalski}/skills/mobile-native";
  pick-ui-library = "${emilkowalski}/skills/pick-ui-library";
  prototype = "${emilkowalski}/skills/prototype";
  remove-animations = "${emilkowalski}/skills/remove-animations";
  review-animations = "${emilkowalski}/skills/review-animations";
  ui-research = "${emilkowalski}/skills/ui-research";
  write-swift = "${emilkowalski}/skills/write-swift";
}
