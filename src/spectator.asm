%include "macros/patch.inc"
%include "macros/hack.inc"
%include "macros/string.inc"
%include "macros/datatypes.inc"
%include "ini.inc"
%include "macro.inc"
%include "ra95.inc"
%include "patch.inc"


extern spawner_is_active
extern SpectatorsArray

gbyte SpectatorCount, 0


%include "src/spectator-shared.asm"

@HACK 0x0045EF20, _BuildingClass__Read_INI_Skip_Dead_Houses
	call 0x004CD0E4 ; HouseTypeClass::From_Name(char *)
	mov bl, al
	mov edx, 0x005E8F5D ; ","
	mov bh, al
	cmp al, 0FFh
	jz 0x0045EF2E ; Code is different for buildings than for other stuff like infantry
	
	pushad
	
	call 0x004D2CB0    ; HouseClass * HouseClass::As_Pointer(HousesType)
    test byte [eax+0x43], 1
    jnz .Next_Iteration
	
	popad	
	jmp 0x0045EF2E
	
.Next_Iteration:
	popad
	jmp 0x0045EED8
@ENDHACK

@HACK 0x004F095B, _InfantryClass__Read_INI_Skip_Dead_Houses
	call 0x004CD0E4 ; HouseTypeClass::From_Name(char *)
	mov bh, al
	cmp al, 0FFh
	jz 0x004F0913
	
	pushad
	
	call 0x004D2CB0 ; HouseClass * HouseClass::As_Pointer(HousesType)
    test byte [eax+0x43], 1
    jnz .Next_Iteration
	
	popad	
	jmp 0x004F0966
.Next_Iteration:
	popad
	jmp 0x004F0913
@ENDHACK

@HACK 0x0058CAD3, _VesselClass__Read_INI_Skip_Dead_Houses
	call 0x004CD0E4 ; HouseTypeClass::From_Name(char *)
	mov bh, al
	cmp al, 0FFh
	jz 0x0058CA8B

	pushad
	
	call 0x004D2CB0    ; HouseClass * HouseClass::As_Pointer(HousesType)
    test byte [eax+0x43], 1
    jnz .Next_Iteration
	
	popad	
	jmp 0x0058CADE

.Next_Iteration:
	popad
	jmp 0x0058CA8B
@ENDHACK

@HACK 0x00581153, _UnitClass__Read_INI_Skip_Dead_Houses
	call 0x004CD0E4 ; HouseTypeClass::From_Name(char *)
	mov bh, al
	cmp al, 0FFh
	jz 0x0058110B
	pushad
	
	call 0x004D2CB0    ; HouseClass * HouseClass::As_Pointer(HousesType)
    test byte [eax+0x43], 1
    jnz .Next_Iteration
	
	popad
	jmp 0x0058115E

.Next_Iteration:
	popad
	jmp 0x0058110B
@ENDHACK

@HACK 0x004D8CB4, _HouseClass__Init_Data_Spectator_Stuff
    pushad
    mov byte [eax+178Fh], dl
    cmp byte [spawner_is_active], 0
    jz .Ret
    mov ebx, eax
    call 0x004D2C48 ;  const HouseClass::operator HousesType(void)
    cmp byte [SpectatorsArray+eax], 0
    jz .Ret
    
    inc byte[SpectatorCount]
    mov eax, ebx
    or byte [eax+0x43], 1 ; Make house dead
	mov dword [eax+EXT_IsSpectator], 1
;    mov eax, 0x00668250
;    mov edx, 1
;    call 0x0052D790
;    mov eax, 0x00668250
;    mov edx, 3
;    call 0x0052D790
    
.Ret:
    popad
    jmp 0x004D8CBA
@ENDHACK

@HACK 0x0053E4FB, _Create_Units_Skip_Dead_Houses
    cmp byte [spawner_is_active], 0
    jz .Ret
    test byte [eax+0x43], 1
    jnz .Spectator

.Ret:
    cmp dword [ebp-0x8C], 0
    jmp 0x0053E502
	
.Spectator:
	jmp 0x0053E4D6
@ENDHACK

