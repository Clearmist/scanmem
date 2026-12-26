"""
    Assembler for x86 programs with 32 and 64 bits, in the syntax of Cheat Engine

    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""

import re

from target import TargetError, parse_cast, parse_number, tokenize_expression

# The instructions, in the notation of the manuals of Intel and AMD:
#
#   name operand,operand = opcode
#
# Operands:
#   b8 r16 r32 r64 xmm ymm mm    register, in the field `reg` of the ModRM byte
#   rm8 ... xm32 xm64 xm128 ...  register or memory of that size, in the field `rm`
#   xrm yrm mrm r16m r32m        only a register, in the field `rm`
#   m m8 ... m256                only memory
#   vxmm vymm vr32 vr64          register, in the field `vvvv` of the VEX prefix
#   ib ibs iw id ids iq          immediate value. The `s` stands for sign-extended to the operand size
#   cb cd                        distance of a jump
#   al ax eax rax cl dx 1 st0    this register or number
#   sti sreg                     floating point stack and segment registers
#   o8 o16 o32 o64               memory without registers, which has a full address
# Opcode:
#   /r /0 ... /7                 ModRM byte with a register or with this number
#   +r +i                        the register is added to the opcode
#   o16 w                        operand size prefix, REX.W
#   66 F2 F3 np                  if they are before 0F, these are mandatory prefixes
#   v128 v256 w0 w1              VEX prefix. The opcode is written as 0F, 0F38 or 0F3A and a byte
#   !64 !32                      does not exist in 64-bit or 32-bit code
# `{a|b|c}` stands for several lines, and picks the same alternative everywhere.
# If several forms fit then the shortest one is used, and the first one of those.
FORMS = '''
{add|or|adc|sbb|and|sub|xor|cmp} rm8,b8 = {00|08|10|18|20|28|30|38} /r
{add|or|adc|sbb|and|sub|xor|cmp} rmv,rv = {01|09|11|19|21|29|31|39} /r
{add|or|adc|sbb|and|sub|xor|cmp} b8,rm8 = {02|0A|12|1A|22|2A|32|3A} /r
{add|or|adc|sbb|and|sub|xor|cmp} rv,rmv = {03|0B|13|1B|23|2B|33|3B} /r
{add|or|adc|sbb|and|sub|xor|cmp} al,ib = {04|0C|14|1C|24|2C|34|3C}
{add|or|adc|sbb|and|sub|xor|cmp} rm8,ib = 80 {/0|/1|/2|/3|/4|/5|/6|/7}
{add|or|adc|sbb|and|sub|xor|cmp} rmv,ibs = 83 {/0|/1|/2|/3|/4|/5|/6|/7}
{add|or|adc|sbb|and|sub|xor|cmp} rav,iv = {05|0D|15|1D|25|2D|35|3D}
{add|or|adc|sbb|and|sub|xor|cmp} rmv,iv = 81 {/0|/1|/2|/3|/4|/5|/6|/7}
mov rm8,b8 = 88 /r
mov rmv,rv = 89 /r
mov b8,rm8 = 8A /r
mov rv,rmv = 8B /r
mov b8,ib = B0 +r
mov r16,iw = o16 B8 +r
mov r32,id = B8 +r
mov rm8,ib = C6 /0
mov rmv,iv = C7 /0
mov r64,iq = w B8 +r
movabs r64,iq = w B8 +r
mov al,o8 = A0
mov ax,o16 = o16 A1
mov eax,o32 = A1
mov rax,o64 = w A1
mov o8,al = A2
mov o16,ax = o16 A3
mov o32,eax = A3
mov o64,rax = w A3
mov m16,sreg = 8C /r
mov r16m,sreg = o16 8C /r
mov r32m,sreg = 8C /r
mov sreg,rm16 = 8E /r
xchg {ax|eax|rax},{r16|r32|r64} = {o16||w} 90 +r
xchg {r16|r32|r64},{ax|eax|rax} = {o16||w} 90 +r
xchg rm8,b8 = 86 /r
xchg rmv,rv = 87 /r
xchg b8,rm8 = 86 /r
xchg rv,rmv = 87 /r
lea rv,m = 8D /r
test rm8,b8 = 84 /r
test rmv,rv = 85 /r
test b8,rm8 = 84 /r
test rv,rmv = 85 /r
test al,ib = A8
test rav,iv = A9
test rm8,ib = F6 /0
test rmv,iv = F7 /0
{inc|dec} r16 = !64 o16 {40|48} +r
{inc|dec} r32 = !64 {40|48} +r
{inc|dec} rm8 = FE {/0|/1}
{inc|dec} rmv = FF {/0|/1}
{not|neg|mul|imul|div|idiv} rm8 = F6 {/2|/3|/4|/5|/6|/7}
{not|neg|mul|imul|div|idiv} rmv = F7 {/2|/3|/4|/5|/6|/7}
imul rv,rmv = 0F AF /r
imul rv,rmv,ibs = 6B /r
imul rv,rmv,iv = 69 /r
{rol|ror|rcl|rcr|shl|sal|shr|sar} rm8,1 = D0 {/0|/1|/2|/3|/4|/4|/5|/7}
{rol|ror|rcl|rcr|shl|sal|shr|sar} rmv,1 = D1 {/0|/1|/2|/3|/4|/4|/5|/7}
{rol|ror|rcl|rcr|shl|sal|shr|sar} rm8,cl = D2 {/0|/1|/2|/3|/4|/4|/5|/7}
{rol|ror|rcl|rcr|shl|sal|shr|sar} rmv,cl = D3 {/0|/1|/2|/3|/4|/4|/5|/7}
{rol|ror|rcl|rcr|shl|sal|shr|sar} rm8,ib = C0 {/0|/1|/2|/3|/4|/4|/5|/7}
{rol|ror|rcl|rcr|shl|sal|shr|sar} rmv,ib = C1 {/0|/1|/2|/3|/4|/4|/5|/7}
{shld|shrd} rmv,rv,ib = 0F {A4|AC} /r
{shld|shrd} rmv,rv,cl = 0F {A5|AD} /r
push r64 = !32 50 +r
push r32 = !64 50 +r
push r16 = o16 50 +r
pop r64 = !32 58 +r
pop r32 = !64 58 +r
pop r16 = o16 58 +r
push rm64 = !32 FF /6
push rm32 = !64 FF /6
push rm16 = o16 FF /6
pop rm64 = !32 8F /0
pop rm32 = !64 8F /0
pop rm16 = o16 8F /0
push ibs = 6A
push ids = 68
{pusha|pushad|popa|popad} = !64 {60|60|61|61}
{pushf|popf} = {9C|9D}
{pushfd|popfd} = !64 {9C|9D}
{pushfq|popfq} = !32 {9C|9D}
call cd = E8
call rm64 = !32 FF /2
call rm32 = !64 FF /2
jmp cb = EB
jmp cd = E9
jmp rm64 = !32 FF /4
jmp rm32 = !64 FF /4
{jo|jno|jb|jc|jnae|jae|jnb|jnc|je|jz|jne|jnz|jbe|jna|ja|jnbe} cb = {70|71|72|72|72|73|73|73|74|74|75|75|76|76|77|77}
{js|jns|jp|jpe|jnp|jpo|jl|jnge|jge|jnl|jle|jng|jg|jnle} cb = {78|79|7A|7A|7B|7B|7C|7C|7D|7D|7E|7E|7F|7F}
{jo|jno|jb|jc|jnae|jae|jnb|jnc|je|jz|jne|jnz|jbe|jna|ja|jnbe} cd = 0F {80|81|82|82|82|83|83|83|84|84|85|85|86|86|87|87}
{js|jns|jp|jpe|jnp|jpo|jl|jnge|jge|jnl|jle|jng|jg|jnle} cd = 0F {88|89|8A|8A|8B|8B|8C|8C|8D|8D|8E|8E|8F|8F}
{loopne|loopnz|loope|loopz|loop} cb = {E0|E0|E1|E1|E2}
jecxz cb = !64 E3
jrcxz cb = !32 E3
{seto|setno|setb|setc|setnae|setae|setnb|setnc|sete|setz|setne|setnz|setbe|setna|seta|setnbe} rm8 = 0F {90|91|92|92|92|93|93|93|94|94|95|95|96|96|97|97} /0
{sets|setns|setp|setpe|setnp|setpo|setl|setnge|setge|setnl|setle|setng|setg|setnle} rm8 = 0F {98|99|9A|9A|9B|9B|9C|9C|9D|9D|9E|9E|9F|9F} /0
{cmovo|cmovno|cmovb|cmovc|cmovnae|cmovae|cmovnb|cmovnc|cmove|cmovz|cmovne|cmovnz|cmovbe|cmovna|cmova|cmovnbe} rv,rmv = 0F {40|41|42|42|42|43|43|43|44|44|45|45|46|46|47|47} /r
{cmovs|cmovns|cmovp|cmovpe|cmovnp|cmovpo|cmovl|cmovnge|cmovge|cmovnl|cmovle|cmovng|cmovg|cmovnle} rv,rmv = 0F {48|49|4A|4A|4B|4B|4C|4C|4D|4D|4E|4E|4F|4F} /r
{ret|retn} = C3
{ret|retn} iw = C2
retf = CB
retf iw = CA
{leave|nop|int3|hlt|cbw|cwde|cwd|cdq|sahf|lahf} = {C9|90|CC|F4|o16 98|98|o16 99|99|9E|9F}
{cdqe|cqo} = {w 98|w 99}
{clc|stc|cmc|cld|std|cli|sti} = {F8|F9|F5|FC|FD|FA|FB}
{cpuid|rdtsc|ud2|syscall|sysenter|emms} = 0F {A2|31|0B|05|34|77}
{rdtscp|xgetbv} = 0F 01 {F9|D0}
{lfence|mfence|sfence} = 0F AE {E8|F0|F8}
pause = F3 90
int ib = CD
nop {rm16|rm32} = {o16|} 0F 1F /0
{movzx|movsx} rv,rm8 = 0F {B6|BE} /r
{movzx|movsx} r32,rm16 = 0F {B7|BF} /r
{movzx|movsx} r64,rm16 = w 0F {B7|BF} /r
{movsxd|movsx} r64,rm32 = w 63 /r
{bt|bts|btr|btc} rmv,rv = 0F {A3|AB|B3|BB} /r
{bt|bts|btr|btc} rmv,ib = 0F BA {/4|/5|/6|/7}
{bsf|bsr} rv,rmv = 0F {BC|BD} /r
{popcnt|tzcnt|lzcnt} rv,rmv = F3 0F {B8|BC|BD} /r
bswap {r32|r64} = {|w} 0F C8 +r
{xadd|cmpxchg} rm8,b8 = 0F {C0|B0} /r
{xadd|cmpxchg} rmv,rv = 0F {C1|B1} /r
cmpxchg8b m64 = 0F C7 /1
cmpxchg16b m128 = w 0F C7 /1
{movsb|cmpsb|stosb|lodsb|scasb} = {A4|A6|AA|AC|AE}
{movsw|cmpsw|stosw|lodsw|scasw} = o16 {A5|A7|AB|AD|AF}
{movsd|cmpsd|stosd|lodsd|scasd} = {A5|A7|AB|AD|AF}
{movsq|cmpsq|stosq|lodsq|scasq} = w {A5|A7|AB|AD|AF}
{ldmxcsr|stmxcsr} m32 = 0F AE {/2|/3}
{fxsave|fxrstor} m = 0F AE {/0|/1}
{prefetchnta|prefetcht0|prefetcht1|prefetcht2} m8 = 0F 18 {/0|/1|/2|/3}

{addps|mulps|subps|minps|divps|maxps} xmm,xm128 = 0F {58|59|5C|5D|5E|5F} /r
{addpd|mulpd|subpd|minpd|divpd|maxpd} xmm,xm128 = 66 0F {58|59|5C|5D|5E|5F} /r
{addss|mulss|subss|minss|divss|maxss} xmm,xm32 = F3 0F {58|59|5C|5D|5E|5F} /r
{addsd|mulsd|subsd|minsd|divsd|maxsd} xmm,xm64 = F2 0F {58|59|5C|5D|5E|5F} /r
{sqrtps|rsqrtps|rcpps} xmm,xm128 = 0F {51|52|53} /r
sqrtpd xmm,xm128 = 66 0F 51 /r
{sqrtss|rsqrtss|rcpss} xmm,xm32 = F3 0F {51|52|53} /r
sqrtsd xmm,xm64 = F2 0F 51 /r
{andps|andnps|orps|xorps|unpcklps|unpckhps} xmm,xm128 = 0F {54|55|56|57|14|15} /r
{andpd|andnpd|orpd|xorpd|unpcklpd|unpckhpd} xmm,xm128 = 66 0F {54|55|56|57|14|15} /r
{ucomiss|comiss} xmm,xm32 = 0F {2E|2F} /r
{ucomisd|comisd} xmm,xm64 = 66 0F {2E|2F} /r
{shufps|cmpps} xmm,xm128,ib = 0F {C6|C2} /r
{shufpd|cmppd} xmm,xm128,ib = 66 0F {C6|C2} /r
cmpss xmm,xm32,ib = F3 0F C2 /r
cmpsd xmm,xm64,ib = F2 0F C2 /r
{cvtsi2ss|cvtsi2sd} xmm,rm32 = {F3|F2} 0F 2A /r
{cvtsi2ss|cvtsi2sd} xmm,rm64 = {F3|F2} w 0F 2A /r
{cvttss2si|cvtss2si} r32,xm32 = F3 0F {2C|2D} /r
{cvttss2si|cvtss2si} r64,xm32 = F3 w 0F {2C|2D} /r
{cvttsd2si|cvtsd2si} r32,xm64 = F2 0F {2C|2D} /r
{cvttsd2si|cvtsd2si} r64,xm64 = F2 w 0F {2C|2D} /r
cvtss2sd xmm,xm32 = F3 0F 5A /r
cvtsd2ss xmm,xm64 = F2 0F 5A /r
{cvtps2pd|cvtdq2pd} xmm,xm64 = {|F3} 0F {5A|E6} /r
{cvtpd2ps|cvtps2dq|cvttpd2dq} xmm,xm128 = 66 0F {5A|5B|E6} /r
cvtdq2ps xmm,xm128 = 0F 5B /r
cvttps2dq xmm,xm128 = F3 0F 5B /r
cvtpd2dq xmm,xm128 = F2 0F E6 /r
{movaps|movups} xmm,xm128 = 0F {28|10} /r
{movaps|movups} xm128,xmm = 0F {29|11} /r
{movapd|movupd|movdqa} xmm,xm128 = 66 0F {28|10|6F} /r
{movapd|movupd|movdqa} xm128,xmm = 66 0F {29|11|7F} /r
movdqu xmm,xm128 = F3 0F 6F /r
movdqu xm128,xmm = F3 0F 7F /r
movss xmm,xm32 = F3 0F 10 /r
movss xm32,xmm = F3 0F 11 /r
movsd xmm,xm64 = F2 0F 10 /r
movsd xm64,xmm = F2 0F 11 /r
{movlps|movhps} xmm,m64 = 0F {12|16} /r
{movlps|movhps} m64,xmm = 0F {13|17} /r
{movlpd|movhpd} xmm,m64 = 66 0F {12|16} /r
{movlpd|movhpd} m64,xmm = 66 0F {13|17} /r
{movhlps|movlhps} xmm,xrm = 0F {12|16} /r
{movmskps|movmskpd|pmovmskb} r32,xrm = {|66|66} 0F {50|50|D7} /r
{movntps|movntpd|movntdq} m128,xmm = {|66|66} 0F {2B|2B|E7} /r
movnti m32,r32 = 0F C3 /r
movnti m64,r64 = w 0F C3 /r
lddqu xmm,m128 = F2 0F F0 /r
{movsldup|movshdup} xmm,xm128 = F3 0F {12|16} /r
movddup xmm,xm64 = F2 0F 12 /r
{haddps|hsubps|addsubps} xmm,xm128 = F2 0F {7C|7D|D0} /r
{haddpd|hsubpd|addsubpd} xmm,xm128 = 66 0F {7C|7D|D0} /r
movd xmm,rm32 = 66 0F 6E /r
movd rm32,xmm = 66 0F 7E /r
movd mm,rm32 = 0F 6E /r
movd rm32,mm = 0F 7E /r
movq xmm,xm64 = F3 0F 7E /r
movq xm64,xmm = 66 0F D6 /r
movq mm,mm64 = 0F 6F /r
movq mm64,mm = 0F 7F /r
{movq|movd} xmm,rm64 = 66 w 0F 6E /r
{movq|movd} rm64,xmm = 66 w 0F 7E /r
{pshufd|pshufhw|pshuflw} xmm,xm128,ib = {66|F3|F2} 0F 70 /r
pshufw mm,mm64,ib = 0F 70 /r
pinsrw xmm,m16,ib = 66 0F C4 /r
pinsrw xmm,r32m,ib = 66 0F C4 /r
pextrw r32,xrm,ib = 66 0F C5 /r
{pshufb|phaddw|phaddd|pmaddubsw|psignb|psignw|psignd|pmulhrsw|pabsb|pabsw|pabsd} xmm,xm128 = 66 0F38 {00|01|02|04|08|09|0A|0B|1C|1D|1E} /r
{ptest|pmuldq|pcmpeqq|packusdw|pcmpgtq|pminsb|pminsd|pminuw|pminud|pmaxsb|pmaxsd|pmaxuw|pmaxud|pmulld} xmm,xm128 = 66 0F38 {17|28|29|2B|37|38|39|3A|3B|3C|3D|3E|3F|40} /r
{pmovsxbw|pmovsxwd|pmovsxdq|pmovzxbw|pmovzxwd|pmovzxdq} xmm,xm64 = 66 0F38 {20|23|25|30|33|35} /r
{pmovsxbd|pmovsxwq|pmovzxbd|pmovzxwq} xmm,xm32 = 66 0F38 {21|24|31|34} /r
{roundps|roundpd|blendps|blendpd|pblendw|palignr|dpps|dppd} xmm,xm128,ib = 66 0F3A {08|09|0C|0D|0E|0F|40|41} /r
{roundss|insertps} xmm,xm32,ib = 66 0F3A {0A|21} /r
roundsd xmm,xm64,ib = 66 0F3A 0B /r
{pextrd|extractps} rm32,xmm,ib = 66 0F3A {16|17} /r
pextrq rm64,xmm,ib = 66 w 0F3A 16 /r
pextrb r32m,xmm,ib = 66 0F3A 14 /r
pextrb m8,xmm,ib = 66 0F3A 14 /r
pinsrb xmm,r32m,ib = 66 0F3A 20 /r
pinsrb xmm,m8,ib = 66 0F3A 20 /r
pinsrd xmm,rm32,ib = 66 0F3A 22 /r
pinsrq xmm,rm64,ib = 66 w 0F3A 22 /r
{psrldq|pslldq} xrm,ib = 66 0F 73 {/3|/7}

{fld|fst|fstp} m32 = D9 {/0|/2|/3}
{fld|fst|fstp} m64 = DD {/0|/2|/3}
{fld|fstp} m80 = DB {/5|/7}
{fld|fst|fstp|fxch|ffree} sti = {D9 C0|DD D0|DD D8|D9 C8|DD C0} +i
{fild|fisttp|fist|fistp} m32 = DB {/0|/1|/2|/3}
{fild|fisttp|fist|fistp} m16 = DF {/0|/1|/2|/3}
{fild|fisttp|fistp} m64 = {DF|DD|DF} {/5|/1|/7}
{fadd|fmul|fcom|fcomp|fsub|fsubr|fdiv|fdivr} m32 = D8 {/0|/1|/2|/3|/4|/5|/6|/7}
{fadd|fmul|fcom|fcomp|fsub|fsubr|fdiv|fdivr} m64 = DC {/0|/1|/2|/3|/4|/5|/6|/7}
{fiadd|fimul|ficom|ficomp|fisub|fisubr|fidiv|fidivr} m32 = DA {/0|/1|/2|/3|/4|/5|/6|/7}
{fiadd|fimul|ficom|ficomp|fisub|fisubr|fidiv|fidivr} m16 = DE {/0|/1|/2|/3|/4|/5|/6|/7}
{fadd|fmul|fsub|fsubr|fdiv|fdivr} st0,sti = D8 {C0|C8|E0|E8|F0|F8} +i
{fadd|fmul|fsubr|fsub|fdivr|fdiv} sti,st0 = DC {C0|C8|E0|E8|F0|F8} +i
{faddp|fmulp|fsubrp|fsubp|fdivrp|fdivp} sti,st0 = DE {C0|C8|E0|E8|F0|F8} +i
{faddp|fmulp|fsubrp|fsubp|fdivrp|fdivp} = DE {C1|C9|E1|E9|F1|F9}
{fcom|fcomp|fucom|fucomp} sti = {D8 D0|D8 D8|DD E0|DD E8} +i
{fcomi|fcomip|fucomi|fucomip} st0,sti = {DB F0|DF F0|DB E8|DF E8} +i
{fcmovb|fcmove|fcmovbe|fcmovu|fcmovnb|fcmovne|fcmovnbe|fcmovnu} st0,sti = {DA C0|DA C8|DA D0|DA D8|DB C0|DB C8|DB D0|DB D8} +i
{fxch|fcompp|fucompp|fchs|fabs|ftst|fxam} = {D9 C9|DE D9|DA E9|D9 E0|D9 E1|D9 E4|D9 E5}
{fld1|fldl2t|fldl2e|fldpi|fldlg2|fldln2|fldz} = D9 {E8|E9|EA|EB|EC|ED|EE}
{f2xm1|fyl2x|fptan|fpatan|fprem1|fdecstp|fincstp|fprem} = D9 {F0|F1|F2|F3|F5|F6|F7|F8}
{fyl2xp1|fsqrt|fsincos|frndint|fscale|fsin|fcos|fnop} = D9 {F9|FA|FB|FC|FD|FE|FF|D0}
{fninit|finit|fnclex|fclex|fwait|wait} = {DB E3|9B DB E3|DB E2|9B DB E2|9B|9B}
{fldcw|fnstcw|fstcw} m16 = {D9 /5|D9 /7|9B D9 /7}
{fnstsw|fstsw} ax = {DF E0|9B DF E0}
{fnstsw|fstsw} m16 = {DD /7|9B DD /7}
{fnstenv|fldenv|fnsave|frstor} m = {D9 /6|D9 /4|DD /6|DD /4}

{vzeroupper|vzeroall} = {v128|v256} np w0 0F 77
{vbroadcastss|vbroadcastsd|vbroadcastss|vbroadcastf128} {xmm,m32|ymm,m64|ymm,m32|ymm,m128} = {v128|v256|v256|v256} 66 w0 0F38 {18|19|18|1A} /r
{vbroadcastss|vbroadcastss|vbroadcastsd} {xmm,xrm|ymm,xrm|ymm,xrm} = {v128|v256|v256} 66 w0 0F38 {18|18|19} /r
{vpbroadcastb|vpbroadcastw|vpbroadcastd|vpbroadcastq} xmm,{xm8|xm16|xm32|xm64} = v128 66 w0 0F38 {78|79|58|59} /r
{vpbroadcastb|vpbroadcastw|vpbroadcastd|vpbroadcastq} ymm,{xm8|xm16|xm32|xm64} = v256 66 w0 0F38 {78|79|58|59} /r
{vextractf128|vextracti128} xm128,ymm,ib = v256 66 w0 0F3A {19|39} /r
{vinsertf128|vinserti128} ymm,vymm,xm128,ib = v256 66 w0 0F3A {18|38} /r
{vperm2f128|vperm2i128} ymm,vymm,ym256,ib = v256 66 w0 0F3A {06|46} /r
{vpermilps|vpermilpd} xmm,xm128,ib = v128 66 w0 0F3A {04|05} /r
{vpermilps|vpermilpd} ymm,ym256,ib = v256 66 w0 0F3A {04|05} /r
'''

# Instructions that exist with the same opcode for MMX, SSE2, and AVX
PACKED_FORMS = '''
punpcklbw 60 punpcklwd 61 punpckldq 62 packsswb 63 pcmpgtb 64 pcmpgtw 65 pcmpgtd 66 packuswb 67
punpckhbw 68 punpckhwd 69 punpckhdq 6A packssdw 6B pcmpeqb 74 pcmpeqw 75 pcmpeqd 76
psrlw D1 psrld D2 psrlq D3 paddq D4 pmullw D5 psubusb D8 psubusw D9 pminub DA pand DB paddusb DC paddusw DD
pmaxub DE pandn DF pavgb E0 psraw E1 psrad E2 pavgw E3 pmulhuw E4 pmulhw E5 psubsb E8 psubsw E9 pminsw EA por EB
paddsb EC paddsw ED pmaxsw EE pxor EF psllw F1 pslld F2 psllq F3 pmuludq F4 pmaddwd F5 psadbw F6
psubb F8 psubw F9 psubd FA psubq FB paddb FC paddw FD paddd FE
'''.split()
PACKED_SHIFTS = {'psrlw': '71 /2', 'psraw': '71 /4', 'psllw': '71 /6', 'psrld': '72 /2', 'psrad': '72 /4',
                 'pslld': '72 /6', 'psrlq': '73 /2', 'psllq': '73 /6'}

# SSE instructions whose AVX variant has one more operand for the first source
AVX_3_OPERANDS = re.compile(r'(add|sub|mul|div|min|max)[ps][sd]|(and|andn|or|xor|unpckl|unpckh)p[sd]|'
                            r'(shuf|cmp)p[sd]|cmps[sd]|sqrts[sd]|r(sqrt|cp)ss|cvtsi2s[sd]|cvts[sd]2s[sd]|'
                            r'(hadd|hsub|addsub)p[sd]|mov(hlps|lhps)|pinsr[bwdq]|insertps|rounds[sd]|'
                            r'(blendp[sd]|pblendw|palignr|dpp[sd])|'
                            r'p(shufb|haddw|haddd|maddubsw|sign[bwd]|mulhrsw|muldq|cmp(eq|gt)q|ackusdw|'
                            r'(min|max)(sb|sd|uw|ud)|mulld)')
AVX_2_OPERANDS = re.compile(r'u?comis[sd]|(sqrt|rsqrt|rcp)p[sd]|cvtt?(s[sd]2si|(ps|dq|pd)2(ps|dq|pd))|'
                            r'mov([au]p[sd]|dq[au]|d|q|mskp[sd]|ntp[sd]|ntdq|s[lh]dup|ddup)|lddqu|roundp[sd]|'
                            r'p(shuf(d|hw|lw)|movmskb|extr[bwdq]|abs[bwd]|test|mov[sz]x\w\w)|extractps|ldmxcsr|stmxcsr')
CMP_PREDICATES = ['eq', 'lt', 'le', 'unord', 'neq', 'nlt', 'nle', 'ord']

SIZES = {'byte': 1, 'word': 2, 'dword': 4, 'fword': 6, 'qword': 8, 'tbyte': 10, 'tword': 10,
         'xword': 10, 'dqword': 16, 'oword': 16, 'xmmword': 16, 'yword': 32, 'ymmword': 32}
SEGMENTS = {'es': 0x26, 'cs': 0x2e, 'ss': 0x36, 'ds': 0x3e, 'fs': 0x64, 'gs': 0x65}
PREFIXES = {'lock': 0xf0, 'rep': 0xf3, 'repe': 0xf3, 'repz': 0xf3, 'repne': 0xf2, 'repnz': 0xf2}
# If the size of memory is not written and more than one is possible, then this one is used
DEFAULT_SIZES = {'movzx': 1, 'movsx': 1}
DEFAULT_SIZE = 4

IMMEDIATE_SIZES = {'ib': 1, 'ibs': 1, 'iw': 2, 'id': 4, 'ids': 4, 'iq': 8, 'cb': 1, 'cd': 4}
REGEX_RM = re.compile(r'(rm|xm|ym|mm|m)(\d*)$')


class AssemblerError(TargetError):
    pass


class UnresolvedName(Exception):
    """
    Raised by the resolver for a label whose address is not known yet
    """


# Registers

class Register():
    def __init__(self, kind, number, size, high=False):
        self.kind = kind # 'r', 'xmm', 'ymm', 'mm', 'st', or 'sreg'
        self.number = number
        self.size = size
        self.high = high # ah, ch, dh, and bh cannot be used together with a REX prefix
        self.needs_rex = kind == 'r' and size == 1 and 4 <= number < 8 and not high


def _make_registers():
    registers = {}
    names = ['ax', 'cx', 'dx', 'bx', 'sp', 'bp', 'si', 'di']
    for i, name in enumerate(names):
        registers['r' + name] = Register('r', i, 8)
        registers['e' + name] = Register('r', i, 4)
        registers[name] = Register('r', i, 2)
        registers[name[0] + 'l' if i < 4 else name + 'l'] = Register('r', i, 1)
        if i < 4:
            registers[name[0] + 'h'] = Register('r', i + 4, 1, True)
    for i in range(8, 16):
        for suffix, size in (('', 8), ('d', 4), ('w', 2), ('b', 1), ('l', 1)):
            registers['r%d%s' % (i, suffix)] = Register('r', i, size)
    for i in range(16):
        registers['xmm%d' % (i,)] = Register('xmm', i, 16)
        registers['ymm%d' % (i,)] = Register('ymm', i, 32)
    for i in range(8):
        registers['mm%d' % (i,)] = Register('mm', i, 8)
        registers['st%d' % (i,)] = registers['st(%d)' % (i,)] = Register('st', i, 10)
    registers['st'] = registers['st0']
    for i, name in enumerate(SEGMENTS):
        registers[name] = Register('sreg', i, 2)
    return registers

REGISTERS = _make_registers()


# Operands

class Memory():
    kind = 'memory'
    def __init__(self, size):
        self.size = size # None if it was not written
        self.segment = None
        self.base = None
        self.index = None
        self.scale = 1
        self.displacement = 0
        self.is_final = True # False if a label in it is not known yet


class Immediate():
    kind = 'immediate'
    def __init__(self, value, is_final, distance):
        self.value = value
        self.is_final = is_final
        self.distance = distance # 'short', 'long', or None


# The forms of the table

class Form():
    def __init__(self, operands, opcode):
        self.operands = operands
        self.prefixes = []
        self.opcode = b''
        self.rex_w = False
        self.modrm = None # 'r' or a number
        self.adds_register = False
        self.vex = None # 0 for 128 bits, 1 for 256
        self.vex_map = None
        self.only = None # the number of bits
        self.operand_size = 4
        tokens = opcode.split()
        for i, token in enumerate(tokens):
            if token == '9B' and i == 0 and len(tokens) > 1: # fwait before an instruction
                self.prefixes.append(0x9b)
            elif token == 'o16':
                self.operand_size = 2
                self.prefixes.append(0x66)
            elif token in ('w', 'w1'):
                self.operand_size = 8
                self.rex_w = True
            elif token in ('np', 'w0'):
                pass
            elif token in ('66', 'F2', 'F3') and not self.opcode:
                self.prefixes.append(int(token, 16))
            elif token in ('v128', 'v256'):
                self.vex = int(token == 'v256')
            elif token in ('!64', '!32'):
                self.only = 32 if token == '!64' else 64
            elif token in ('+r', '+i'):
                self.adds_register = True
            elif token[0] == '/':
                self.modrm = 'r' if token == '/r' else int(token[1])
            else:
                self.opcode += bytes.fromhex(token)
        if self.vex is not None:
            for number, escape in ((2, b'\x0f\x38'), (3, b'\x0f\x3a'), (1, b'\x0f')):
                if self.opcode.startswith(escape):
                    self.vex_map = number
                    self.opcode = self.opcode[len(escape):]
                    break
        # the memory or register operand of ModRM
        self.rm_index = None
        for i, operand in enumerate(operands):
            if operand in ('xrm', 'yrm', 'mrm', 'r16m', 'r32m') or (self.modrm is not None and REGEX_RM.match(operand)
                                                             and operand != 'mm'):
                self.rm_index = i


# Replace each {a|b} by the alternative with the same index, all groups of a line have the same number of them
def _expand_alternatives(line):
    groups = re.findall(r'\{([^}]*)\}', line)
    if not groups:
        return [line]
    alternatives = [group.split('|') for group in groups]
    count = len(alternatives[0])
    assert all(len(i) == count for i in alternatives), line
    result = []
    for i in range(count):
        parts = iter(alternatives)
        result.append(re.sub(r'\{[^}]*\}', lambda match: next(parts)[i], line))
    return result


# Replace the operands for all of 16, 32, and 64 bits
def _expand_sizes(operands, opcode):
    if not re.search(r'\b(rv|rmv|rav|iv)\b', operands):
        return [(operands, opcode)]
    result = []
    for bits, prefix, accumulator, immediate in ((32, '', 'eax', 'id'), (64, 'w ', 'rax', 'ids'), (16, 'o16 ', 'ax', 'iw')):
        new = re.sub(r'\brmv\b', 'rm%d' % (bits,), operands)
        new = re.sub(r'\brv\b', 'r%d' % (bits,), new)
        new = re.sub(r'\brav\b', accumulator, new)
        new = re.sub(r'\biv\b', immediate, new)
        # mandatory prefixes are before REX
        match = re.match(r'(F3 )?(.*)', opcode)
        result.append((new, prefix + match.group(2) if not match.group(1) else
                            ('o16 F3 ' if bits == 16 else 'F3 ' + prefix) + match.group(2)))
    return result


def _make_forms():
    forms = {}
    def add(name, operands, opcode):
        forms.setdefault(name, []).append(Form([i for i in operands.split(',') if i], opcode))

    def add_avx(name, operands, opcode):
        opcode = re.sub(r'\bw\b', 'w1', opcode)
        if not re.match(r'(66|F2|F3)\b', opcode):
            opcode = 'np ' + opcode
        operands = operands.split(',')
        is_3_operands = AVX_3_OPERANDS.fullmatch(name) is not None
        if 'mm' in operands or '' in operands or (name == 'movd' and 'w1' in opcode): # there is no AVX for MMX registers
            return
        if is_3_operands:
            operands.insert(1, 'vxmm')
        elif not AVX_2_OPERANDS.fullmatch(name):
            return
        add('v' + name, ','.join(operands), 'v128 ' + opcode)
        # the loads and stores of parts of a register do not exist for 256 bits
        if 'xm128' in operands or 'm128' in operands or (name.startswith('movmsk') or name == 'pmovmskb'):
            if name in ('cvtpd2ps', 'cvttpd2dq', 'cvtpd2dq', 'dppd'):
                return # these have special names or operands
            wide = [{'xmm': 'ymm', 'vxmm': 'vymm', 'xm128': 'ym256', 'm128': 'm256', 'xrm': 'yrm'}.get(i, i)
                    for i in operands]
            add('v' + name, ','.join(wide), 'v256 ' + opcode)

    for line in FORMS.split('\n'):
        if not line:
            continue
        for alternative in _expand_alternatives(line):
            left, opcode = (i.strip() for i in alternative.split('='))
            name, _space, operands = left.partition(' ')
            for new_operands, new_opcode in _expand_sizes(operands, opcode):
                add(name, new_operands, new_opcode)
                if new_opcode and not name.startswith('v'):
                    add_avx(name, new_operands, new_opcode)

    for name, opcode in zip(PACKED_FORMS[::2], PACKED_FORMS[1::2]):
        add(name, 'xmm,xm128', '66 0F %s /r' % (opcode,))
        add(name, 'mm,mm32' if name in ('punpcklbw', 'punpcklwd', 'punpckldq') else 'mm,mm64', '0F %s /r' % (opcode,))
        add('v' + name, 'xmm,vxmm,xm128', 'v128 66 0F %s /r' % (opcode,))
        is_shift = name in PACKED_SHIFTS # the number of bits is always in an xmm register
        add('v' + name, 'ymm,vymm,' + ('xm128' if is_shift else 'ym256'), 'v256 66 0F %s /r' % (opcode,))
    for name, opcode in PACKED_SHIFTS.items():
        add(name, 'xrm,ib', '66 0F ' + opcode)
        add(name, 'mrm,ib', '0F ' + opcode)
        add('v' + name, 'vxmm,xrm,ib', 'v128 66 0F ' + opcode)
        add('v' + name, 'vymm,yrm,ib', 'v256 66 0F ' + opcode)
    for name in ('movss', 'movsd'):
        opcode = ('F3' if name == 'movss' else 'F2') + ' 0F %s /r'
        memory = 'm32' if name == 'movss' else 'm64'
        add('v' + name, 'xmm,' + memory, 'v128 ' + opcode % ('10',))
        add('v' + name, memory + ',xmm', 'v128 ' + opcode % ('11',))
        add('v' + name, 'xmm,vxmm,xrm', 'v128 ' + opcode % ('10',))
    # fused multiply-add
    for order, base in (('132', 0x90), ('213', 0xa0), ('231', 0xb0)):
        for name, offset in (('fmadd', 8), ('fmsub', 10), ('fnmadd', 12), ('fnmsub', 14)):
            for kind, size in (('s', 32), ('d', 64)):
                w = 'w1' if kind == 'd' else 'w0'
                for vector, register, memory in (('v128', 'xmm', 'xm128'), ('v256', 'ymm', 'ym256')):
                    add('v%s%sp%s' % (name, order, kind), '%s,v%s,%s' % (register, register, memory),
                        '%s 66 %s 0F38 %02X /r' % (vector, w, base + offset))
                add('v%s%ss%s' % (name, order, kind), 'xmm,vxmm,xm%d' % (size,),
                    'v128 66 %s 0F38 %02X /r' % (w, base + offset + 1))
    return forms


class Assembler():
    """
    resolve: function that returns the address of a name. It can raise UnresolvedName.
    """
    _forms = None

    def __init__(self, is_64bit, resolve):
        self.is_64bit = is_64bit
        self.resolve = resolve
        self.has_unresolved = False # was there a name without an address in the last instruction?
        if Assembler._forms is None:
            Assembler._forms = _make_forms()

    # is this an instruction?
    @classmethod
    def is_mnemonic(cls, name):
        if cls._forms is None:
            cls._forms = _make_forms()
        return name.lower() in cls._forms or name.lower() in PREFIXES

    # Parsing

    def _is_register(self, text):
        register = REGISTERS.get(text)
        if register is None or self.is_64bit:
            return register is not None
        # these only exist in 64-bit code, so in 32-bit code they can be names
        return not (register.kind == 'r' and (register.size == 8 or register.number >= 8 or register.needs_rex)
                    or register.kind in ('xmm', 'ymm') and register.number >= 8)

    # Return the sum of all numbers and names in an expression, and whether all of them are known.
    # If `memory` is given then registers are stored there.
    def _evaluate(self, text, memory=None):
        value = 0
        is_final = True
        tokens = tokenize_expression(text)
        pos = 0
        def fail():
            raise AssemblerError(_('Bad operand: %s') % (text,))
        sign = 1
        expects_term = True
        while pos < len(tokens):
            kind, token = tokens[pos]
            if kind == 'operator':
                if token not in '+-' or (expects_term and pos > 0 and tokens[pos - 1][1] not in '+-'):
                    fail()
                sign = -sign if token == '-' and expects_term else -1 if token == '-' else \
                       sign if expects_term else 1
                expects_term = True
                pos += 1
                continue
            if not expects_term:
                fail()
            # a product of numbers, names, and at most one register
            product = 1
            register = None
            while True:
                if pos >= len(tokens) or tokens[pos][0] == 'operator':
                    fail()
                kind, token = tokens[pos]
                pos += 1
                if kind == 'word' and memory is not None and self._is_register(token.lower()):
                    if register is not None:
                        fail()
                    register = REGISTERS[token.lower()]
                elif kind == 'cast':
                    product *= parse_cast(token)
                else:
                    number = parse_number(token) if kind == 'word' else None
                    if number is None:
                        try:
                            number = self.resolve(token)
                        except UnresolvedName:
                            number = self.address # probably it is close to this instruction
                            is_final = False
                            self.has_unresolved = True
                    product *= number
                if pos < len(tokens) and tokens[pos] == ('operator', '*'):
                    pos += 1
                else:
                    break
            if register is None:
                value += sign * product
            else:
                if sign < 0 or not self._add_register(memory, register, product):
                    fail()
            expects_term = False
            sign = 1
        if expects_term:
            fail()
        return value, is_final

    def _add_register(self, memory, register, scale):
        if register.kind != 'r' or register.size not in (4, 8) or scale not in (1, 2, 4, 8):
            return False
        if scale == 1 and memory.base is None:
            memory.base = register
        elif memory.index is None:
            memory.index = register
            memory.scale = scale
        else:
            return False
        return True

    def _parse_operand(self, text):
        original = text
        lower = re.sub(r'\s+', ' ', text.strip().lower())
        register = REGISTERS.get(re.sub(r'\s', '', lower))
        if register is not None and self._is_register(re.sub(r'\s', '', lower)):
            return register
        size = None
        match = re.match(r'\s*(%s)\b\s*(?:ptr\b)?\s*(?=[\[\w])' % ('|'.join(SIZES),), text, re.IGNORECASE)
        if match and ('[' in text):
            size = SIZES[match.group(1).lower()]
            text = text[match.end():]
        segment = None
        match = re.match(r'\s*([c-gs]s)\s*:', text, re.IGNORECASE)
        if match:
            segment = match.group(1).lower()
            text = text[match.end():]
        match = re.match(r'\s*([^\[\]]*)\[([^\[\]]*)\]\s*$', text)
        if match:
            memory = Memory(size)
            inside = match.group(2)
            inner = re.match(r'\s*([c-gs]s)\s*:(.*)', inside, re.IGNORECASE)
            if inner:
                segment, inside = inner.group(1).lower(), inner.group(2)
            if match.group(1).strip(): # e.g. symbol[rax]
                inside = match.group(1) + '+' + inside
            memory.segment = segment
            memory.displacement, memory.is_final = self._evaluate(inside, memory)
            return memory
        if '[' in text or ']' in text or segment:
            raise AssemblerError(_('Bad operand: %s') % (original,))
        distance = None
        match = re.match(r'\s*(short|near|long)\b', text, re.IGNORECASE)
        if match:
            distance = 'short' if match.group(1).lower() == 'short' else 'long'
            text = text[match.end():]
        value, is_final = self._evaluate(text)
        return Immediate(value, is_final, distance)

    # Matching

    # does the operand fit? returns the size of a memory operand
    def _matches(self, wanted, operand, form):
        kind = operand.kind
        if kind == 'immediate':
            if wanted == '1':
                return operand.is_final and operand.value == 1
            if wanted not in IMMEDIATE_SIZES:
                return False
            if wanted == 'cb':
                return operand.distance != 'long'
            if wanted == 'cd':
                return operand.distance != 'short'
            return operand.distance is None and self._get_immediate(wanted, operand, form) is not None
        if kind == 'memory':
            if re.match(r'o\d', wanted):
                size = int(wanted[1:]) // 8
                return operand.base is None and operand.index is None and operand.size in (None, size)
            match = REGEX_RM.match(wanted)
            if not match or wanted == 'mm':
                return False
            if not match.group(2):
                return True
            return operand.size in (None, int(match.group(2)) // 8)
        # registers
        if wanted in REGISTERS:
            return operand is REGISTERS[wanted]
        if wanted in ('xmm', 'ymm', 'mm', 'sreg', 'sti'):
            return kind == {'sti': 'st'}.get(wanted, wanted)
        if wanted in ('xrm', 'yrm', 'mrm'):
            return kind == {'x': 'xmm', 'y': 'ymm', 'm': 'mm'}[wanted[0]]
        if wanted in ('vxmm', 'vymm'):
            return kind == wanted[1:]
        if wanted.startswith(('xm', 'ym')):
            return kind == wanted[0] + 'mm'
        if wanted in ('mm32', 'mm64'):
            return kind == 'mm'
        match = re.match(r'(?:rm?|b)(\d+)m?$', wanted)
        return match is not None and kind == 'r' and operand.size == int(match.group(1)) // 8

    # Return the bytes of a number, or None if it does not fit
    def _get_immediate(self, wanted, operand, form):
        size = IMMEDIATE_SIZES[wanted]
        value = operand.value
        # the size of the operation that the number is for
        full_size = form.operand_size
        if form.operands[0] in ('ibs', 'ids'): # push
            full_size = 8 if self.is_64bit else 4
        if wanted in ('ibs', 'ids'):
            if not operand.is_final and size == 1:
                return None
            full_bits = 8 * full_size
            if not -(1 << (full_bits - 1)) <= value < 1 << full_bits:
                return None
            # e.g. FFFFFFFF is the same as -1 for 32 bits
            value = (value + (1 << (full_bits - 1))) % (1 << full_bits) - (1 << (full_bits - 1))
            if not -(1 << (8 * size - 1)) <= value < 1 << (8 * size - 1):
                return None
        elif not -(1 << (8 * size - 1)) <= value < 1 << (8 * size):
            return None
        elif not operand.is_final and size == 1:
            return None
        return (value % (1 << 8 * size)).to_bytes(size, 'little')

    # Encoding

    # Return ModRM, SIB, and displacement, and the bits X and B of REX. For an address that
    # is relative to the next instruction, the distance is calculated with `end`.
    def _encode_memory(self, memory, reg_field, position, tail_size):
        base, index, scale = memory.base, memory.index, memory.scale
        displacement = memory.displacement
        def modrm(mod, rm):
            return bytes([mod << 6 | (reg_field & 7) << 3 | rm])
        def to_disp32(value):
            limit = 1 << 31
            if not self.is_64bit or (base or index or REGISTERS['eax']).size == 4 and (base or index):
                value = (value + limit) % (1 << 32) - limit # it wraps around
            elif value >= (1 << 64) - limit:
                value -= 1 << 64
            if not -limit <= value < limit:
                raise AssemblerError(_('The address %X is out of reach') % (memory.displacement,))
            return value.to_bytes(4, 'little', signed=True)

        if index is not None and index.number == 4: # esp and rsp cannot be the index
            if scale != 1 or base is None or base.number == 4:
                raise AssemblerError(_('This register cannot be used as an index'))
            base, index = index, base
        if base is not None and index is not None and base.size != index.size:
            raise AssemblerError(_('The registers of an address must have the same size'))
        if base is None and index is not None and scale == 1:
            base, index = index, None
        if base is None and index is None:
            if not self.is_64bit:
                return modrm(0, 5) + to_disp32(displacement), 0, 0
            if memory.segment not in ('fs', 'gs'):
                distance = displacement - (self.address + position + 5 + tail_size)
                if -(1 << 31) <= distance < 1 << 31:
                    return modrm(0, 5) + distance.to_bytes(4, 'little', signed=True), 0, 0
            return modrm(0, 4) + b'\x25' + to_disp32(displacement), 0, 0

        rex_x = index.number >> 3 if index else 0
        rex_b = base.number >> 3 if base else 0
        if base is None: # scaled index only
            return (modrm(0, 4) + bytes([{1: 0, 2: 1, 4: 2, 8: 3}[scale] << 6 | (index.number & 7) << 3 | 5])
                    + to_disp32(displacement), rex_x, 0)
        disp = to_disp32(displacement)
        value = int.from_bytes(disp, 'little', signed=True)
        if value == 0 and base.number & 7 != 5 and memory.is_final:
            mod, disp = 0, b''
        elif -128 <= value < 128 and memory.is_final:
            mod, disp = 1, disp[:1]
        else:
            mod = 2
        if index is None and base.number & 7 != 4:
            return modrm(mod, base.number & 7) + disp, 0, rex_b
        sib = {1: 0, 2: 1, 4: 2, 8: 3}[scale] << 6 | ((index.number & 7) if index else 4) << 3 | (base.number & 7)
        return modrm(mod, 4) + bytes([sib]) + disp, rex_x, rex_b

    def _encode(self, form, operands):
        if form.only == (32 if self.is_64bit else 64):
            raise AssemblerError(_('This instruction does not exist in this kind of program'))
        reg_field = 0
        vex_register = 0
        added = None
        tail = b''
        jump = None
        prefix = b''
        rm = None
        registers = []
        absolute = None
        for i, (wanted, operand) in enumerate(zip(form.operands, operands)):
            if operand.kind == 'immediate':
                if wanted in ('cb', 'cd'):
                    jump = (operand, IMMEDIATE_SIZES[wanted])
                elif wanted != '1':
                    tail += self._get_immediate(wanted, operand, form)
                continue
            if operand.kind == 'memory':
                if operand.segment:
                    prefix += bytes([SEGMENTS[operand.segment]])
                register = operand.base or operand.index
                if register is not None and register.size == 4 and self.is_64bit:
                    prefix += b'\x67'
                if register is not None and register.size == 8 and not self.is_64bit:
                    raise AssemblerError(_('This instruction does not exist in this kind of program'))
                if wanted[0] == 'o':
                    absolute = operand
                else:
                    rm = operand
                continue
            registers.append(operand)
            if i == form.rm_index:
                rm = operand
            elif wanted in REGISTERS:
                pass
            elif wanted[0] == 'v':
                vex_register = operand.number
            elif form.adds_register:
                added = operand
            else:
                reg_field = operand.number
        if isinstance(form.modrm, int):
            reg_field = form.modrm

        # everything before ModRM has a known size except for a VEX prefix, which has 2 or 3 bytes
        rex_x = rex_b = 0
        opcode = form.opcode
        rex_r = reg_field >> 3
        if added is not None:
            opcode = opcode[:-1] + bytes([opcode[-1] + (added.number & 7)])
            rex_b = added.number >> 3
        prefix += bytes(form.prefixes) if form.vex is None else b''

        def make_head(rex_x, rex_b):
            if form.vex is not None:
                pp = {0x66: 1, 0xf3: 2, 0xf2: 3}[form.prefixes[0]] if form.prefixes else 0
                last = (~vex_register & 15) << 3 | form.vex << 2 | pp
                if form.vex_map == 1 and not (rex_x or rex_b or form.rex_w):
                    return prefix + bytes([0xc5, (1 - rex_r) << 7 | last]) + opcode
                return prefix + bytes([0xc4, (1 - rex_r) << 7 | (1 - rex_x) << 6 | (1 - rex_b) << 5 | form.vex_map,
                                       form.rex_w << 7 | last]) + opcode
            rex = form.rex_w << 3 | rex_r << 2 | rex_x << 1 | rex_b
            if rex or any(r.needs_rex for r in registers):
                if not self.is_64bit:
                    raise AssemblerError(_('This instruction does not exist in this kind of program'))
                if any(r.high for r in registers):
                    raise AssemblerError(_('ah, bh, ch, and dh cannot be used in this instruction'))
                return prefix + bytes([0x40 | rex]) + opcode
            return prefix + opcode

        if isinstance(rm, Memory):
            _body, rex_x, rex_b = self._encode_memory(rm, reg_field, 0, 0) if rm.base or rm.index else (None, 0, 0)
            head = make_head(rex_x, rex_b)
            body = self._encode_memory(rm, reg_field, len(head), len(tail))[0]
        elif rm is not None:
            head = make_head(0, rm.number >> 3)
            body = bytes([0xc0 | (reg_field & 7) << 3 | (rm.number & 7)])
        else:
            head = make_head(0, rex_b)
            body = b''
        if absolute is not None:
            size = 8 if self.is_64bit else 4
            body = (absolute.displacement % (1 << 8 * size)).to_bytes(size, 'little')
        if jump is not None:
            operand, size = jump
            # the prefix 66 is never used with jumps
            distance = operand.value - (self.address + len(head) + size)
            if not self.is_64bit:
                distance = (distance + (1 << 31)) % (1 << 32) - (1 << 31)
            if size == 1 and not operand.is_final and operand.distance != 'short':
                return None
            if not -(1 << (8 * size - 1)) <= distance < 1 << (8 * size - 1):
                if operand.is_final:
                    if size == 1 and operand.distance != 'short':
                        return None # there is probably a longer form
                    raise AssemblerError(_('The jump to %X is too far') % (operand.value,))
                distance = 0
            tail = distance.to_bytes(size, 'little', signed=True)
        return head + body + tail

    def assemble(self, text, address):
        """
        Returns the bytes of one instruction
        """
        self.address = address
        self.has_unresolved = False
        prefix = b''
        name, _space, rest = text.strip().partition(' ')
        name = name.lower()
        while name in PREFIXES and rest.strip():
            prefix += bytes([PREFIXES[name]])
            name, _space, rest = rest.strip().partition(' ')
            name = name.lower()
        self.address += len(prefix)

        if '\t' in name:
            name, _tab, more = name.partition('\t')
            rest = more + ' ' + rest
        texts = [i.strip() for i in split_operands(rest)]
        # names for the comparisons of floats, e.g. cmpltss
        match = re.match(r'(v?cmp)(%s)([ps][sd])$' % ('|'.join(CMP_PREDICATES),), name)
        if match and name not in self._forms:
            name = match.group(1) + match.group(3)
            texts.append('%X' % (CMP_PREDICATES.index(match.group(2)),))
        if name == 'jmp' and texts and re.match(r'far\b', texts[0], re.IGNORECASE):
            return prefix + self._assemble_far_jump(texts[0][3:])
        if name not in self._forms:
            raise AssemblerError(_('Unknown instruction: %s') % (name,))

        operands = [self._parse_operand(i) for i in texts]
        if name == 'xchg' and texts and self.is_64bit and operands[0] is operands[-1] is REGISTERS['eax']:
            return prefix + b'\x87\xc0' # the short form would be a nop
        forms = [form for form in self._forms[name] if len(form.operands) == len(operands) and
                 all(self._matches(wanted, operand, form) for wanted, operand in zip(form.operands, operands))
                 and form.only != (32 if self.is_64bit else 64)]
        if not forms:
            raise AssemblerError(_('The operands do not fit this instruction: %s') % (text.strip(),))

        # choose the size of memory if it is not clear
        for i, operand in enumerate(operands):
            if operand.kind == 'memory' and operand.size is None:
                def get_size(form):
                    match = re.search(r'\d+$', form.operands[i])
                    return int(match.group()) // 8 if match else None
                default = DEFAULT_SIZES.get(name, DEFAULT_SIZE)
                if any(get_size(form) == default for form in forms):
                    forms = [form for form in forms if get_size(form) == default]
                else:
                    forms = [form for form in forms if get_size(form) == get_size(forms[0])]

        best = None
        error = None
        for form in forms:
            try:
                code = self._encode(form, operands)
            except AssemblerError as e:
                error = e
                continue
            if code is not None and (best is None or len(code) < len(best)):
                best = code
        if best is None:
            raise error or AssemblerError(_('The jump is too far: %s') % (text.strip(),))
        return prefix + best

    # a jump to any address: jmp [rip+0], followed by the address
    def _assemble_far_jump(self, text):
        operand = self._parse_operand(text)
        if operand.kind != 'immediate' or not self.is_64bit:
            raise AssemblerError(_('Bad operand: %s') % (text.strip(),))
        return b'\xff\x25\0\0\0\0' + (operand.value % (1 << 64)).to_bytes(8, 'little')


# Split at commas that are not in quotes or brackets
def split_operands(text):
    if not text.strip():
        return []
    parts = ['']
    quote = None
    for char in text:
        if quote:
            quote = None if char == quote else quote
        elif char in '"\'':
            quote = char
        elif char == ',':
            parts.append('')
            continue
        parts[-1] += char
    return parts
