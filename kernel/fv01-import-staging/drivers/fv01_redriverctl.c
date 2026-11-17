#include <errno.h>
#include <fcntl.h>
#include <linux/i2c-dev.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

static int open_dev(int addr) {
    int fd = open("/dev/i2c-14", O_RDWR);
    if (fd < 0) { perror("open /dev/i2c-14"); return -1; }
    if (ioctl(fd, I2C_SLAVE_FORCE, addr) < 0) { perror("I2C_SLAVE"); close(fd); return -1; }
    return fd;
}

int main(int argc, char **argv) {
    if (argc < 3 || argc > 4) {
        fprintf(stderr, "usage: %s read|write REG [VALUE]\n", argv[0]);
        return 2;
    }
    unsigned reg = strtoul(argv[2], NULL, 0);
    if (reg > 0xff) return 2;
    int fd = open_dev(0x1c);
    if (fd < 0) return 1;
    unsigned char buf[2] = {(unsigned char)reg, 0};
    if (!strcmp(argv[1], "read") && argc == 3) {
        if (write(fd, buf, 1) != 1) { perror("register select"); close(fd); return 1; }
        if (read(fd, buf, 1) != 1) { perror("register read"); close(fd); return 1; }
        printf("reg[0x%02x]=0x%02x\n", reg, buf[0]);
    } else if (!strcmp(argv[1], "write") && argc == 4) {
        unsigned val = strtoul(argv[3], NULL, 0);
        if (val > 0xff) { close(fd); return 2; }
        buf[1] = (unsigned char)val;
        if (write(fd, buf, 2) != 2) { perror("register write"); close(fd); return 1; }
        printf("wrote reg[0x%02x]=0x%02x\n", reg, val);
    } else {
        close(fd);
        return 2;
    }
    close(fd);
    return 0;
}