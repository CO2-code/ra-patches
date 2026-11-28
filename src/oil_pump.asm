%include "macros/patch.inc"
%include "macros/hack.inc"
%include "macros/datatypes.inc"
%include "ra95.inc"

; Oil Pump (V19, STRUCT_PUMP) works like the RA2/RA3 tech oil derrick:
;  * an owned, live pump earns credits every few seconds (src/oil_pump-func.c)
;  * Engineers can capture it, so neutral pumps become a map objective

cextern OilPump_Pay

%assign STRUCT_PUMP                 63
%assign BTYPE_ENUM                  0x1A4   ; BuildingTypeClass: STRUCT_ value (int8)
%assign BTYPE_FLAGS                 0x192   ; BuildingTypeClass: bit field byte holding IsCaptureable
%assign BTYPE_IS_CAPTUREABLE        0x20    ; bit 5

; HouseClass::AI(void) - income tick.
; Runs once per house per game frame. Hooked at 0x004D416A, just after the start of the
; function where all paths rejoin. The earlier bytes are taken by other patches:
; src/radar_spectator.asm owns 0x004D4145-0x004D414B and src/coop.asm jumps from
; 0x004D415D to 0x004D416A (so the hook starts exactly at that jump target). The hook
; replaces
;   mov  eax, [ebp-0x58]       ; 8B 45 A8
;   test byte [eax+0x43], 4    ; F6 40 43 04   (both re-executed below)
; and the jz at 0x004D4171 still sees the right flags. HouseClass *this is at [ebp-0x58].
@HACK 0x004D416A, _HouseClass__AI_Oil_Pump_Income
    pushad
    push    dword [ebp-0x58]        ; HouseClass *
    call    OilPump_Pay
    add     esp, 4
    popad

    mov     eax, [ebp-0x58]
    test    byte [eax+0x43], 4
    jmp     0x004D4171
@ENDHACK

; BuildingTypeClass::Read_INI(CCINIClass &) - make the Oil Pump capturable.
; The game reads "Capturable=" from rules.ini into the IsCaptureable bit; V19 is not
; capturable there by default, so force the bit on for STRUCT_PUMP after that read.
; Replaces the tail of the bit-store sequence (esi = BuildingTypeClass *this,
; edx = &bit field byte, eax = the bit already shifted into place):
;   mov [edx], bl   ; 88 1A
;   shl eax, 5      ; C1 E0 05
;   or  [edx], eax  ; 09 02    (re-executed below)
@HACK 0x00453EFC, _BuildingTypeClass__Read_INI_Oil_Pump_Capturable
    mov     [edx], bl
    shl     eax, 5
    or      [edx], eax

    cmp     byte [esi+BTYPE_ENUM], STRUCT_PUMP
    jnz     .done
    or      byte [edx], BTYPE_IS_CAPTUREABLE
.done:
    jmp     0x00453F03
@ENDHACK
