%include "macros/patch.inc"
%include "macros/hack.inc"
%include "macros/extern.inc"
%include "macros/datatypes.inc"

%define REPLAY_SPECTATOR
%ifndef REPLAY_NATIVE
%define SPECTATOR_LEGACY_STATS
%endif

%include "src/spectator-shared.asm"
