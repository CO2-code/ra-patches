%include "macros/patch.inc"
%include "macros/hack.inc"
%include "macros/datatypes.inc"
%include "ra95.inc"

; Oil Pump (V19, STRUCT_PUMP) works like the RA2/RA3 tech oil derrick:
;  * owned, live pumps pay periodic credits (src/oil_pump-func.c -> OilPump_Pay)
;  * first capture by a non-neutral house pays a one-time startup bonus (OilPump_OnCapture)
;  * Engineers always show the capture cursor and capture it in 1 hit at any HP
;  * V19 is forced capturable, repairable, and unsellable even if [V19] is missing from INI

cextern OilPump_Pay
cextern OilPump_OnCapture

%assign STRUCT_PUMP                 63
%assign RTTI_BUILDING               5
%assign BLD_CLASS_ID                0x0CD   ; BuildingClass: CCPtr to BuildingTypeClass
%assign BLD_FLAGS2                  0x0D7   ; BuildingClass: IsCaptured bit 2 (0x04)
%assign BTYPE_STRENGTH              0x12A   ; ObjectTypeClass: int16 MaxStrength
%assign BTYPE_FLAGS2                0x139   ; TechnoTypeClass: IsRepairable bit 7 (0x80)
%assign BTYPE_FLAGS                 0x192   ; BuildingTypeClass: IsCaptureable bit 5 (0x20)
%assign BTYPE_FLAGS_HI              0x193   ; BuildingTypeClass: IsUnsellable bit 0 (0x01)
%assign BTYPE_ENUM                  0x1A4   ; BuildingTypeClass: STRUCT_ value (int8)
%assign BTYPE_IS_CAPTUREABLE        0x20
%assign BTYPE_IS_REPAIRABLE         0x80
%assign BTYPE_IS_UNSELLABLE         0x01
%assign OIL_PUMP_FALLBACK_HP        400

; HouseClass::AI(void) - income tick.
; Runs once per house per game frame. Hooked at 0x004D423E, where every path through the
; first half of HouseClass::AI rejoins. Nothing else patches 0x4D423E-0x4D4244.
; Replaces:
;   mov  eax, [ebp-0x58]       ; 8B 45 A8
;   test byte [eax+0x43], 2    ; F6 40 43 02
@HACK 0x004D423E, _HouseClass__AI_Oil_Pump_Income
    pushad
    push    dword [ebp-0x58]        ; HouseClass *
    call    OilPump_Pay
    add     esp, 4
    popad
    mov     eax, [ebp-0x58]
    test    byte [eax+0x43], 2
    jmp     0x004D4245
@ENDHACK

; BuildingTypeClass::Read_INI(CCINIClass &) - force Oil Pump flags at shared epilogue.
; Hooking inside the "Capturable=" handler (0x00453EFC) was skipped whenever [V19] was
; absent from rules.ini / scenario INI because Read_INI jumps straight to 0x00453FFB.
; Hooking the single epilogue at 0x00453FFB (esi = this, eax = return bool) runs for
; every BuildingTypeClass and enforces RA2 Oil Derrick flags on STRUCT_PUMP:
;   * IsCaptureable = 1
;   * IsRepairable  = 1 (required by InfantryClass::What_Action for Engineer entry)
;   * IsUnsellable  = 1
;   * MaxStrength fallback (400) if 0
; Replaces:
;   lea esp, [ebp-0x10] / pop edi / pop esi / pop ecx / pop ebx / pop ebp / ret
@HACK 0x00453FFB, _BuildingTypeClass__Read_INI_Oil_Pump_Setup
    cmp     byte [esi+BTYPE_ENUM], STRUCT_PUMP
    jne     .done
    or      byte [esi+BTYPE_FLAGS], BTYPE_IS_CAPTUREABLE
    or      byte [esi+BTYPE_FLAGS2], BTYPE_IS_REPAIRABLE
    or      byte [esi+BTYPE_FLAGS_HI], BTYPE_IS_UNSELLABLE
    cmp     word [esi+BTYPE_STRENGTH], 0
    jne     .done
    mov     word [esi+BTYPE_STRENGTH], OIL_PUMP_FALLBACK_HP
.done:
    lea     esp, [ebp-0x10]
    pop     edi
    pop     esi
    pop     ecx
    pop     ebx
    pop     ebp
    ret
@ENDHACK

; InfantryClass::What_Action(ObjectClass *) - show capture cursor on Oil Pump at any HP.
; Vanilla Engineers only see ACTION_CAPTURE (9) when Health_Ratio <= EngineerCaptureLevel
; (25%), otherwise ACTION_DAMAGE (0x1B). For STRUCT_PUMP, always show ACTION_CAPTURE.
; Replaces:
;   test byte [eax+0x192], 0x20 ; F6 80 92 01 00 00 20
;   jz   0x004EFCD1             ; 74 41
@HACK 0x004EFC87, _InfantryClass__What_Action_Oil_Pump_Capture
    test    byte [eax+BTYPE_FLAGS], BTYPE_IS_CAPTUREABLE
    jz      .not_capturable
    cmp     byte [eax+BTYPE_ENUM], STRUCT_PUMP
    je      .capture_cursor
    jmp     0x004EFC90
.capture_cursor:
    jmp     0x004EFCB5
.not_capturable:
    jmp     0x004EFCD1
@ENDHACK

; InfantryClass::Per_Cell_Process(PCPType) - 1-hit Engineer capture on Oil Pump at any HP.
; State at 0x004EC594: edi = target ObjectClass *, ebx = IsCaptureable (0/1),
; eax = (Health_Ratio <= EngineerCaptureLevel) (0/1).
; Replaces:
;   jz   0x004EC644             ; 0F 84 AA 00 00 00
;   test ebx, ebx               ; 85 DB
;   jz   0x004EC644             ; 0F 84 A2 00 00 00
@HACK 0x004EC594, _InfantryClass__Per_Cell_Process_Oil_Pump_Capture
    test    ebx, ebx
    jz      .damage_instead
    test    eax, eax
    jnz     .do_capture
    cmp     byte [edi], RTTI_BUILDING
    jne     .damage_instead
    mov     edx, [edi+BLD_CLASS_ID]
    cmp     edx, -1
    je      .damage_instead
    mov     eax, [0x0060181C]       ; BuildingTypeClass heap
    test    eax, eax
    jz      .damage_instead
    imul    edx, [eax+0x04]         ; edx *= stride
    add     edx, [eax+0x10]         ; edx = BuildingTypeClass *
    cmp     byte [edx+BTYPE_ENUM], STRUCT_PUMP
    je      .do_capture
.damage_instead:
    jmp     0x004EC644
.do_capture:
    jmp     0x004EC5A2
@ENDHACK

; BuildingClass::Captured(HouseClass *) - one-time RA2-style capture cash bonus.
; Runs right before IsCaptured (bit 2 of +0xD7) is set so re-captures never re-pay.
; Registers live across this point: eax = BuildingClass *, ebx = old HouseClass *,
; esi = TARGET, [ebp-0x28] = capturing HouseClass *.
; Replaces:
;   or byte [eax+0xD7], 4       ; 80 88 D7 00 00 00 04
@HACK 0x0045B314, _BuildingClass__Captured_Oil_Pump_Bonus
    pushad
    push    dword [ebp-0x28]
    push    eax
    call    OilPump_OnCapture
    add     esp, 8
    popad
    or      byte [eax+BLD_FLAGS2], 0x04
    jmp     0x0045B31B
@ENDHACK
