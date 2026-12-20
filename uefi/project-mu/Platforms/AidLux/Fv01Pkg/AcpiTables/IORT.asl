// SPDX-License-Identifier: BSD-2-Clause-Patent
/*
 * AidLux FV01 / A6490PF1 (Qualcomm QCS6490) Cropped Boot-Safe IORT
 * - Retains APSS/System SMMUv2 (arm,mmu-500 @ 0x15000000, Span 0x100000)
 * - Uses ACPI_IORT_ID_SINGLE_MAPPING (Flags = 0x00000001) required by mainline Linux arm64 iort.c
 * - Maps active board Named Components 1:1 with fv01-unified-v10.dts:
 *     \_SB.UFS0 -> StreamID 0x0080 (DMA Coherent = 1)
 *     \_SB.URS0 -> StreamID 0x00E0 (DMA Coherent = 0)
 *     \_SB.XHC1 -> StreamID 0x00A0 (DMA Coherent = 0)
 *     \_SB.SDC2 -> StreamID 0x0100 (DMA Coherent = 1)
 * - Strips unclocked PCIe Root Complexes and phone GPU/Camera/Modem nodes.
 */
/*
 * Intel ACPI Component Architecture
 * AML/ASL+ Disassembler version 20230628 (64-bit version)
 * Copyright (c) 2000 - 2023 Intel Corporation
 * 
 * Disassembly of /var/tmp/fv01-uefi-work/Mu-Silicium/Silicium-ACPI/Platforms/AidLux/fv01/IORT_seed.aml, Thu Nov 12 10:31:05 2026
 *
 * ACPI Data Table [IORT]
 *
 * Format: [HexOffset DecimalOffset ByteLength]  FieldName : FieldValue (in hex)
 */

[000h 0000 004h]                   Signature : "IORT"    [IO Remapping Table]
[004h 0004 004h]                Table Length : 00000434
[008h 0008 001h]                    Revision : 00
[009h 0009 001h]                    Checksum : D1
[00Ah 0010 006h]                      Oem ID : "QCOM  "
[010h 0016 008h]                Oem Table ID : "QCS6490 "
[018h 0024 004h]                Oem Revision : 00006490
[01Ch 0028 004h]             Asl Compiler ID : "INTL"
[020h 0032 004h]       Asl Compiler Revision : 20230628

[024h 0036 004h]                  Node Count : 00000005
[028h 0040 004h]                 Node Offset : 00000030
[02Ch 0044 004h]                    Reserved : 00000000

[030h 0048 001h]                        Type : 03
[031h 0049 002h]                      Length : 0314
[033h 0051 001h]                    Revision : 00
[034h 0052 004h]                    Reserved : 00000000
[038h 0056 004h]               Mapping Count : 00000000
[03Ch 0060 004h]              Mapping Offset : 00000000

[040h 0064 008h]                Base Address : 0000000015000000
[048h 0072 008h]                        Span : 0000000000100000
[050h 0080 004h]                       Model : 00000003
[054h 0084 004h]       Flags (decoded below) : 00000000
                               DVM Supported : 0
                               Coherent Walk : 0
[058h 0088 004h]     Global Interrupt Offset : 0000003C
[05Ch 0092 004h]     Context Interrupt Count : 00000050
[060h 0096 004h]    Context Interrupt Offset : 0000004C
[064h 0100 004h]         PMU Interrupt Count : 00000009
[068h 0104 004h]        PMU Interrupt Offset : 000002CC

[06Ch 0108 004h]                     NSgIrpt : 00000061
[070h 0112 004h] NSgIrpt Flags (decoded below) : 00000000
                              Edge Triggered : 0
[074h 0116 004h]                  NSgCfgIrpt : 00000000
[078h 0120 004h] NSgCfgIrpt Flags (decoded below) : 00000000
                              Edge Triggered : 0
[07Ch 0124 008h]           Context Interrupt : 0000000100000080
[084h 0132 008h]           Context Interrupt : 0000000100000081
[08Ch 0140 008h]           Context Interrupt : 0000000100000082
[094h 0148 008h]           Context Interrupt : 0000000100000083
[09Ch 0156 008h]           Context Interrupt : 0000000100000084
[0A4h 0164 008h]           Context Interrupt : 0000000100000085
[0ACh 0172 008h]           Context Interrupt : 0000000100000086
[0B4h 0180 008h]           Context Interrupt : 0000000100000087
[0BCh 0188 008h]           Context Interrupt : 0000000100000088
[0C4h 0196 008h]           Context Interrupt : 0000000100000089
[0CCh 0204 008h]           Context Interrupt : 000000010000008A
[0D4h 0212 008h]           Context Interrupt : 000000010000008B
[0DCh 0220 008h]           Context Interrupt : 000000010000008C
[0E4h 0228 008h]           Context Interrupt : 000000010000008D
[0ECh 0236 008h]           Context Interrupt : 000000010000008E
[0F4h 0244 008h]           Context Interrupt : 000000010000008F
[0FCh 0252 008h]           Context Interrupt : 0000000100000090
[104h 0260 008h]           Context Interrupt : 0000000100000091
[10Ch 0268 008h]           Context Interrupt : 0000000100000092
[114h 0276 008h]           Context Interrupt : 0000000100000093
[11Ch 0284 008h]           Context Interrupt : 0000000100000094
[124h 0292 008h]           Context Interrupt : 0000000100000095
[12Ch 0300 008h]           Context Interrupt : 0000000100000096
[134h 0308 008h]           Context Interrupt : 00000001000000D5
[13Ch 0316 008h]           Context Interrupt : 00000001000000D6
[144h 0324 008h]           Context Interrupt : 00000001000000D7
[14Ch 0332 008h]           Context Interrupt : 00000001000000D8
[154h 0340 008h]           Context Interrupt : 00000001000000D9
[15Ch 0348 008h]           Context Interrupt : 00000001000000DA
[164h 0356 008h]           Context Interrupt : 00000001000000DB
[16Ch 0364 008h]           Context Interrupt : 00000001000000DC
[174h 0372 008h]           Context Interrupt : 00000001000000DD
[17Ch 0380 008h]           Context Interrupt : 00000001000000DE
[184h 0388 008h]           Context Interrupt : 00000001000000DF
[18Ch 0396 008h]           Context Interrupt : 00000001000000E0
[194h 0404 008h]           Context Interrupt : 000000010000015B
[19Ch 0412 008h]           Context Interrupt : 000000010000015C
[1A4h 0420 008h]           Context Interrupt : 000000010000015D
[1ACh 0428 008h]           Context Interrupt : 000000010000015E
[1B4h 0436 008h]           Context Interrupt : 000000010000015F
[1BCh 0444 008h]           Context Interrupt : 0000000100000160
[1C4h 0452 008h]           Context Interrupt : 0000000100000161
[1CCh 0460 008h]           Context Interrupt : 0000000100000162
[1D4h 0468 008h]           Context Interrupt : 0000000100000163
[1DCh 0476 008h]           Context Interrupt : 0000000100000164
[1E4h 0484 008h]           Context Interrupt : 0000000100000165
[1ECh 0492 008h]           Context Interrupt : 0000000100000166
[1F4h 0500 008h]           Context Interrupt : 0000000100000167
[1FCh 0508 008h]           Context Interrupt : 0000000100000168
[204h 0516 008h]           Context Interrupt : 0000000100000169
[20Ch 0524 008h]           Context Interrupt : 000000010000016A
[214h 0532 008h]           Context Interrupt : 000000010000016B
[21Ch 0540 008h]           Context Interrupt : 000000010000016C
[224h 0548 008h]           Context Interrupt : 000000010000016D
[22Ch 0556 008h]           Context Interrupt : 000000010000016E
[234h 0564 008h]           Context Interrupt : 000000010000016F
[23Ch 0572 008h]           Context Interrupt : 0000000100000170
[244h 0580 008h]           Context Interrupt : 0000000100000171
[24Ch 0588 008h]           Context Interrupt : 0000000100000172
[254h 0596 008h]           Context Interrupt : 0000000100000173
[25Ch 0604 008h]           Context Interrupt : 0000000100000174
[264h 0612 008h]           Context Interrupt : 0000000100000175
[26Ch 0620 008h]           Context Interrupt : 0000000100000176
[274h 0628 008h]           Context Interrupt : 0000000100000177
[27Ch 0636 008h]           Context Interrupt : 0000000100000178
[284h 0644 008h]           Context Interrupt : 0000000100000179
[28Ch 0652 008h]           Context Interrupt : 00000001000001AB
[294h 0660 008h]           Context Interrupt : 00000001000001AC
[29Ch 0668 008h]           Context Interrupt : 00000001000001AD
[2A4h 0676 008h]           Context Interrupt : 00000001000001AE
[2ACh 0684 008h]           Context Interrupt : 00000001000001AF
[2B4h 0692 008h]           Context Interrupt : 00000001000001B0
[2BCh 0700 008h]           Context Interrupt : 00000001000001B1
[2C4h 0708 008h]           Context Interrupt : 00000001000001B2
[2CCh 0716 008h]           Context Interrupt : 00000001000001B3
[2D4h 0724 008h]           Context Interrupt : 00000001000001B4
[2DCh 0732 008h]           Context Interrupt : 00000001000001B5
[2E4h 0740 008h]           Context Interrupt : 00000001000001B6
[2ECh 0748 008h]           Context Interrupt : 00000001000001B7
[2F4h 0756 008h]           Context Interrupt : 00000001000001B8
[2FCh 0764 008h]               PMU Interrupt : 0000000100000064
[304h 0772 008h]               PMU Interrupt : 0000000100000065
[30Ch 0780 008h]               PMU Interrupt : 0000000100000066
[314h 0788 008h]               PMU Interrupt : 0000000100000067
[31Ch 0796 008h]               PMU Interrupt : 0000000100000068
[324h 0804 008h]               PMU Interrupt : 0000000100000069
[32Ch 0812 008h]               PMU Interrupt : 000000010000007E
[334h 0820 008h]               PMU Interrupt : 000000010000007F
[33Ch 0828 008h]               PMU Interrupt : 00000001000001CA

[344h 0836 001h]                        Type : 01
[345h 0837 002h]                      Length : 003C
[347h 0839 001h]                    Revision : 00
[348h 0840 004h]                    Reserved : 00000000
[34Ch 0844 004h]               Mapping Count : 00000001
[350h 0848 004h]              Mapping Offset : 00000028

[354h 0852 004h]                  Node Flags : 00000000
[358h 0856 008h]           Memory Properties : [IORT Memory Access Properties]
[358h 0856 004h]             Cache Coherency : 00000001
[35Ch 0860 001h]       Hints (decoded below) : 00
                                   Transient : 0
                              Write Allocate : 0
                               Read Allocate : 0
                                    Override : 0
[35Dh 0861 002h]                    Reserved : 0000
[35Fh 0863 001h] Memory Flags (decoded below) : 01
                                   Coherency : 1
                            Device Attribute : 0
[360h 0864 001h]           Memory Size Limit : 24
[361h 0865 00Ah]                 Device Name : "\_SB.UFS0"
[36Bh 0875 001h]                     Padding : 49                                              /* I */\

[36Ch 0876 004h]                  Input base : 00000000
[370h 0880 004h]                    ID Count : 00000000
[374h 0884 004h]                 Output Base : 00000080
[378h 0888 004h]            Output Reference : 00000030
[37Ch 0892 004h]       Flags (decoded below) : 00000001
                              Single Mapping : 1

[380h 0896 001h]                        Type : 01
[381h 0897 002h]                      Length : 003C
[383h 0899 001h]                    Revision : 00
[384h 0900 004h]                    Reserved : 00000000
[388h 0904 004h]               Mapping Count : 00000001
[38Ch 0908 004h]              Mapping Offset : 00000028

[390h 0912 004h]                  Node Flags : 00000000
[394h 0916 008h]           Memory Properties : [IORT Memory Access Properties]
[394h 0916 004h]             Cache Coherency : 00000000
[398h 0920 001h]       Hints (decoded below) : 00
                                   Transient : 0
                              Write Allocate : 0
                               Read Allocate : 0
                                    Override : 0
[399h 0921 002h]                    Reserved : 0000
[39Bh 0923 001h] Memory Flags (decoded below) : 00
                                   Coherency : 0
                            Device Attribute : 0
[39Ch 0924 001h]           Memory Size Limit : 24
[39Dh 0925 00Ah]                 Device Name : "\_SB.URS0"
[3A7h 0935 001h]                     Padding : 49                                              /* I */\

[3A8h 0936 004h]                  Input base : 00000000
[3ACh 0940 004h]                    ID Count : 00000000
[3B0h 0944 004h]                 Output Base : 000000E0
[3B4h 0948 004h]            Output Reference : 00000030
[3B8h 0952 004h]       Flags (decoded below) : 00000001
                              Single Mapping : 1

[3BCh 0956 001h]                        Type : 01
[3BDh 0957 002h]                      Length : 003C
[3BFh 0959 001h]                    Revision : 00
[3C0h 0960 004h]                    Reserved : 00000000
[3C4h 0964 004h]               Mapping Count : 00000001
[3C8h 0968 004h]              Mapping Offset : 00000028

[3CCh 0972 004h]                  Node Flags : 00000000
[3D0h 0976 008h]           Memory Properties : [IORT Memory Access Properties]
[3D0h 0976 004h]             Cache Coherency : 00000000
[3D4h 0980 001h]       Hints (decoded below) : 00
                                   Transient : 0
                              Write Allocate : 0
                               Read Allocate : 0
                                    Override : 0
[3D5h 0981 002h]                    Reserved : 0000
[3D7h 0983 001h] Memory Flags (decoded below) : 00
                                   Coherency : 0
                            Device Attribute : 0
[3D8h 0984 001h]           Memory Size Limit : 24
[3D9h 0985 00Ah]                 Device Name : "\_SB.XHC1"
[3E3h 0995 001h]                     Padding : 49                                              /* I */\

[3E4h 0996 004h]                  Input base : 00000000
[3E8h 1000 004h]                    ID Count : 00000000
[3ECh 1004 004h]                 Output Base : 000000A0
[3F0h 1008 004h]            Output Reference : 00000030
[3F4h 1012 004h]       Flags (decoded below) : 00000001
                              Single Mapping : 1

[3F8h 1016 001h]                        Type : 01
[3F9h 1017 002h]                      Length : 003C
[3FBh 1019 001h]                    Revision : 00
[3FCh 1020 004h]                    Reserved : 00000000
[400h 1024 004h]               Mapping Count : 00000001
[404h 1028 004h]              Mapping Offset : 00000028

[408h 1032 004h]                  Node Flags : 00000000
[40Ch 1036 008h]           Memory Properties : [IORT Memory Access Properties]
[40Ch 1036 004h]             Cache Coherency : 00000001
[410h 1040 001h]       Hints (decoded below) : 00
                                   Transient : 0
                              Write Allocate : 0
                               Read Allocate : 0
                                    Override : 0
[411h 1041 002h]                    Reserved : 0000
[413h 1043 001h] Memory Flags (decoded below) : 01
                                   Coherency : 1
                            Device Attribute : 0
[414h 1044 001h]           Memory Size Limit : 24
[415h 1045 00Ah]                 Device Name : "\_SB.SDC2"
[41Fh 1055 001h]                     Padding : 49                                              /* I */\

[420h 1056 004h]                  Input base : 00000000
[424h 1060 004h]                    ID Count : 00000000
[428h 1064 004h]                 Output Base : 00000100
[42Ch 1068 004h]            Output Reference : 00000030
[430h 1072 004h]       Flags (decoded below) : 00000001
                              Single Mapping : 1

Raw Table Data: Length 1076 (0x434)

    0000: 49 4F 52 54 34 04 00 00 00 D1 51 43 4F 4D 20 20  // IORT4.....QCOM  
    0010: 51 43 53 36 34 39 30 20 90 64 00 00 49 4E 54 4C  // QCS6490 .d..INTL
    0020: 28 06 23 20 05 00 00 00 30 00 00 00 00 00 00 00  // (.# ....0.......
    0030: 03 14 03 00 00 00 00 00 00 00 00 00 00 00 00 00  // ................
    0040: 00 00 00 15 00 00 00 00 00 00 10 00 00 00 00 00  // ................
    0050: 03 00 00 00 00 00 00 00 3C 00 00 00 50 00 00 00  // ........<...P...
    0060: 4C 00 00 00 09 00 00 00 CC 02 00 00 61 00 00 00  // L...........a...
    0070: 00 00 00 00 00 00 00 00 00 00 00 00 80 00 00 00  // ................
    0080: 01 00 00 00 81 00 00 00 01 00 00 00 82 00 00 00  // ................
    0090: 01 00 00 00 83 00 00 00 01 00 00 00 84 00 00 00  // ................
    00A0: 01 00 00 00 85 00 00 00 01 00 00 00 86 00 00 00  // ................
    00B0: 01 00 00 00 87 00 00 00 01 00 00 00 88 00 00 00  // ................
    00C0: 01 00 00 00 89 00 00 00 01 00 00 00 8A 00 00 00  // ................
    00D0: 01 00 00 00 8B 00 00 00 01 00 00 00 8C 00 00 00  // ................
    00E0: 01 00 00 00 8D 00 00 00 01 00 00 00 8E 00 00 00  // ................
    00F0: 01 00 00 00 8F 00 00 00 01 00 00 00 90 00 00 00  // ................
    0100: 01 00 00 00 91 00 00 00 01 00 00 00 92 00 00 00  // ................
    0110: 01 00 00 00 93 00 00 00 01 00 00 00 94 00 00 00  // ................
    0120: 01 00 00 00 95 00 00 00 01 00 00 00 96 00 00 00  // ................
    0130: 01 00 00 00 D5 00 00 00 01 00 00 00 D6 00 00 00  // ................
    0140: 01 00 00 00 D7 00 00 00 01 00 00 00 D8 00 00 00  // ................
    0150: 01 00 00 00 D9 00 00 00 01 00 00 00 DA 00 00 00  // ................
    0160: 01 00 00 00 DB 00 00 00 01 00 00 00 DC 00 00 00  // ................
    0170: 01 00 00 00 DD 00 00 00 01 00 00 00 DE 00 00 00  // ................
    0180: 01 00 00 00 DF 00 00 00 01 00 00 00 E0 00 00 00  // ................
    0190: 01 00 00 00 5B 01 00 00 01 00 00 00 5C 01 00 00  // ....[.......\...
    01A0: 01 00 00 00 5D 01 00 00 01 00 00 00 5E 01 00 00  // ....].......^...
    01B0: 01 00 00 00 5F 01 00 00 01 00 00 00 60 01 00 00  // ...._.......`...
    01C0: 01 00 00 00 61 01 00 00 01 00 00 00 62 01 00 00  // ....a.......b...
    01D0: 01 00 00 00 63 01 00 00 01 00 00 00 64 01 00 00  // ....c.......d...
    01E0: 01 00 00 00 65 01 00 00 01 00 00 00 66 01 00 00  // ....e.......f...
    01F0: 01 00 00 00 67 01 00 00 01 00 00 00 68 01 00 00  // ....g.......h...
    0200: 01 00 00 00 69 01 00 00 01 00 00 00 6A 01 00 00  // ....i.......j...
    0210: 01 00 00 00 6B 01 00 00 01 00 00 00 6C 01 00 00  // ....k.......l...
    0220: 01 00 00 00 6D 01 00 00 01 00 00 00 6E 01 00 00  // ....m.......n...
    0230: 01 00 00 00 6F 01 00 00 01 00 00 00 70 01 00 00  // ....o.......p...
    0240: 01 00 00 00 71 01 00 00 01 00 00 00 72 01 00 00  // ....q.......r...
    0250: 01 00 00 00 73 01 00 00 01 00 00 00 74 01 00 00  // ....s.......t...
    0260: 01 00 00 00 75 01 00 00 01 00 00 00 76 01 00 00  // ....u.......v...
    0270: 01 00 00 00 77 01 00 00 01 00 00 00 78 01 00 00  // ....w.......x...
    0280: 01 00 00 00 79 01 00 00 01 00 00 00 AB 01 00 00  // ....y...........
    0290: 01 00 00 00 AC 01 00 00 01 00 00 00 AD 01 00 00  // ................
    02A0: 01 00 00 00 AE 01 00 00 01 00 00 00 AF 01 00 00  // ................
    02B0: 01 00 00 00 B0 01 00 00 01 00 00 00 B1 01 00 00  // ................
    02C0: 01 00 00 00 B2 01 00 00 01 00 00 00 B3 01 00 00  // ................
    02D0: 01 00 00 00 B4 01 00 00 01 00 00 00 B5 01 00 00  // ................
    02E0: 01 00 00 00 B6 01 00 00 01 00 00 00 B7 01 00 00  // ................
    02F0: 01 00 00 00 B8 01 00 00 01 00 00 00 64 00 00 00  // ............d...
    0300: 01 00 00 00 65 00 00 00 01 00 00 00 66 00 00 00  // ....e.......f...
    0310: 01 00 00 00 67 00 00 00 01 00 00 00 68 00 00 00  // ....g.......h...
    0320: 01 00 00 00 69 00 00 00 01 00 00 00 7E 00 00 00  // ....i.......~...
    0330: 01 00 00 00 7F 00 00 00 01 00 00 00 CA 01 00 00  // ................
    0340: 01 00 00 00 01 3C 00 00 00 00 00 00 01 00 00 00  // .....<..........
    0350: 28 00 00 00 00 00 00 00 01 00 00 00 00 00 00 01  // (...............
    0360: 24 5C 5F 53 42 2E 55 46 53 30 00 00 00 00 00 00  // $\_SB.UFS0......
    0370: 00 00 00 00 80 00 00 00 30 00 00 00 01 00 00 00  // ........0.......
    0380: 01 3C 00 00 00 00 00 00 01 00 00 00 28 00 00 00  // .<..........(...
    0390: 00 00 00 00 00 00 00 00 00 00 00 00 24 5C 5F 53  // ............$\_S
    03A0: 42 2E 55 52 53 30 00 00 00 00 00 00 00 00 00 00  // B.URS0..........
    03B0: E0 00 00 00 30 00 00 00 01 00 00 00 01 3C 00 00  // ....0........<..
    03C0: 00 00 00 00 01 00 00 00 28 00 00 00 00 00 00 00  // ........(.......
    03D0: 00 00 00 00 00 00 00 00 24 5C 5F 53 42 2E 58 48  // ........$\_SB.XH
    03E0: 43 31 00 00 00 00 00 00 00 00 00 00 A0 00 00 00  // C1..............
    03F0: 30 00 00 00 01 00 00 00 01 3C 00 00 00 00 00 00  // 0........<......
    0400: 01 00 00 00 28 00 00 00 00 00 00 00 01 00 00 00  // ....(...........
    0410: 00 00 00 01 24 5C 5F 53 42 2E 53 44 43 32 00 00  // ....$\_SB.SDC2..
    0420: 00 00 00 00 00 00 00 00 00 01 00 00 30 00 00 00  // ............0...
    0430: 01 00 00 00                                      // ....
