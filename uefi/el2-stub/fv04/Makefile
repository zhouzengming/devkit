# SPDX-License-Identifier: BSD-3-Clause
CROSS_COMPILE ?= aarch64-linux-gnu-
CC            := $(CROSS_COMPILE)gcc
LD            := $(CROSS_COMPILE)ld
OBJDUMP       := $(CROSS_COMPILE)objdump

BUILD_DIR     ?= build
ELF_OUT       := $(BUILD_DIR)/qcs8550-el2-stub.elf
DUMP_OUT      := $(BUILD_DIR)/qcs8550-el2-stub.disasm

CFLAGS        := -march=armv8.2-a -nostdlib -ffreestanding -Wa,--fatal-warnings
LDFLAGS       := -nostdlib -T linker.lds --build-id=none -z max-page-size=4096

.PHONY: all clean

all: $(ELF_OUT) $(DUMP_OUT)

$(BUILD_DIR):
	mkdir -p $(BUILD_DIR)

$(BUILD_DIR)/start.o: start.S | $(BUILD_DIR)
	$(CC) $(CFLAGS) -c $< -o $@

$(ELF_OUT): $(BUILD_DIR)/start.o linker.lds
	$(LD) $(LDFLAGS) $< -o $@

$(DUMP_OUT): $(ELF_OUT)
	$(OBJDUMP) -d -h -p $< > $@

clean:
	rm -rf $(BUILD_DIR)
