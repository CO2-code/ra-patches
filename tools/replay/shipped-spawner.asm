; Adapter for package ra95.dat SHA256 3d9eef850b9d59191330d3dc4a60ca1a1741663d62bf4c817f1203db813af60e.
; These addresses belong to this package's already-linked spawner, not Westwood.
; Normal source builds use the corresponding changes in src/spawn.asm instead.
%include "macros/patch.inc"
%include "macros/datatypes.inc"
cextern Replay_Load_Header
%ifdef REPLAY_NATIVE
cextern NativeReplay_Bootstrap
cextern Replay_Native_Setup
cextern NativeReplay_ModeValue
@LJMP 0x6F2C19, Replay_Native_Bootstrap
@LJMP 0x6F37C0, Replay_Native_Mode
@LJMP 0x6F36CD, Replay_Native_Network
%endif

@SET 0x006F381B, db 2              ; playback, not attract
@CLEAR 0x006F3809, 0x90, 0x006F3813 ; postpone header until final options
@CALL 0x006F3861, Replay_Load_Header
@LJMP 0x006F3866, Replay_Header_Loaded
@CALL 0x006F3CAC, Replay_Start_Scenario
@CALL 0x006F3CCF, Replay_Create_Connections
@LJMP 0x006F387C, Replay_Open_Failed
@LJMP 0x006EEF50, Replay_Quick_Save ; src/quick_save.asm
@LJMP 0x006EEF90, Replay_Quick_Load
@LJMP 0x006F1C80, Replay_Connection_Lost ; src/auto_snapshot.asm

[section .text]
%ifdef REPLAY_NATIVE
Replay_Native_Network:
    cmp dword [NativeReplay_ModeValue], 2
    je 0x6F3789
    cmp byte [0x67F2B4], 4
    jmp 0x6F36D4

Replay_Native_Bootstrap:
    pushad
    call NativeReplay_Bootstrap
    test eax, eax
    popad
    jz 0x6F3D34
    mov edx, 0x6FC199
    jmp 0x6F2C1E

Replay_Native_Mode:
    call Replay_Native_Setup
    test eax, eax
    js Replay_Open_Failed
    jz .legacy
    test byte [0x680151], 2
    jnz 0x6F3866
    jmp 0x6F3883
.legacy:
    mov ecx, 0
    jmp 0x6F37C5
%endif
Replay_Header_Loaded:
    test eax, eax
    jz Replay_Open_Failed
    xor eax, eax
    mov edx, -3
    jmp 0x006F386D

Replay_Start_Scenario:
    test byte [0x00680151], 1
    jz .start
    pushad
    mov eax, 0x006800F1
    call 0x004F8718
    popad
.start:
    jmp 0x0053A0A4

Replay_Create_Connections:
    test byte [0x00680151], 2
    jz .live
    mov eax, 1
    ret
.live:
    jmp 0x0054A4F8

; Quick Save would replace the viewer's real save. Quick Load would load a match
; that has nothing to do with the replay.
Replay_Quick_Save:
    test byte [0x00680151], 2
    jnz Replay_Quick_Ignored
    cmp byte [0x0067F2B4], 0
    jmp 0x006EEF57
Replay_Quick_Load:
    test byte [0x00680151], 2
    jnz Replay_Quick_Ignored
    cmp byte [0x0067F2B4], 0
    jmp 0x006EEF97
Replay_Quick_Ignored:
    ret

; No map snapshot file for a connection that was lost in the recorded match.
Replay_Connection_Lost:
    test byte [0x00680151], 2
    jnz 0x006F1C90
    cmp dword [0x0070147D], 0
    jmp 0x006F1C87

Replay_Open_Failed:
    mov byte [0x00680151], 0
    mov dword [0x00669924], 0
    xor eax, eax
    jmp 0x006F3D39
