#define _GNU_SOURCE
#define _POSIX_C_SOURCE 200809L

#include "jobs.h"

#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define NS_PER_SECOND 1000000000ULL
#define NS_PER_MS 1000000ULL
#define MAX_DURATION_MS 120000ULL
#define MAX_WARM_CALLS 10000000ULL

static Job active_job = NULL;

typedef struct {
    uint64_t calls;
    uint64_t elapsed_ns;
} RunResult;

static uint64_t monotonic_ns(void)
{
    struct timespec ts;

    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        perror("clock_gettime");
        exit(EXIT_FAILURE);
    }

    return (uint64_t)ts.tv_sec * NS_PER_SECOND +
           (uint64_t)ts.tv_nsec;
}

static int parse_number(const char *text, uint64_t *value)
{
    if (text == NULL || *text == '\0' ||
        *text == '-' || *text == '+') {
        return 0;
    }

    errno = 0;
    char *end = NULL;
    unsigned long long parsed = strtoull(text, &end, 10);

    if (errno != 0 || end == text || *end != '\0') {
        return 0;
    }

    *value = (uint64_t)parsed;
    return 1;
}

static int pin_to_cpu(uint64_t cpu)
{
    if (cpu >= CPU_SETSIZE) {
        return 0;
    }

    cpu_set_t mask;
    CPU_ZERO(&mask);
    CPU_SET((int)cpu, &mask);

    return sched_setaffinity(0, sizeof(mask), &mask) == 0;
}

static int sleep_until(uint64_t target_ns)
{
    struct timespec target;

    target.tv_sec = (time_t)(target_ns / NS_PER_SECOND);
    target.tv_nsec = (long)(target_ns % NS_PER_SECOND);

    int result;

    do {
        result = clock_nanosleep(
            CLOCK_MONOTONIC,
            TIMER_ABSTIME,
            &target,
            NULL
        );
    } while (result == EINTR);

    return result == 0;
}

static RunResult execute_for_ms(uint64_t duration_ms)
{
    RunResult result = {0, 0};

    uint64_t start = monotonic_ns();
    uint64_t deadline = start + duration_ms * NS_PER_MS;

    /*
     * Checking the clock after every job call introduces
     * extra overhead. Check after batches of 16 calls.
     */
    do {
        for (int i = 0; i < 16; ++i) {
            active_job();
            ++result.calls;
        }
    } while (monotonic_ns() < deadline);

    result.elapsed_ns = monotonic_ns() - start;
    return result;
}

int main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr,
                "Usage: %s SERIAL SLOT CPU\n", argv[0]);
        return EXIT_FAILURE;
    }

    uint64_t serial = 0;
    uint64_t slot = 0;
    uint64_t cpu = 0;

    if (!parse_number(argv[1], &serial) ||
        !parse_number(argv[2], &slot) ||
        !parse_number(argv[3], &cpu) ||
        serial > UINT32_MAX ||
        slot >= NUM_JOBS) {
        fprintf(stderr, "Invalid serial, slot or CPU\n");
        return EXIT_FAILURE;
    }

    if (!pin_to_cpu(cpu)) {
        perror("Initial CPU pinning failed");
        return EXIT_FAILURE;
    }

    /*
     * Faculty library is initialized exactly once
     * for this persistent worker process.
     */
    jobs_init((uint32_t)serial);

    active_job = jobs[slot];

    if (active_job == NULL) {
        fprintf(stderr, "Faculty job pointer is NULL\n");
        return EXIT_FAILURE;
    }

    /*
     * Python receives one complete response per line.
     * This avoids waiting for buffered stdout.
     */
    setvbuf(stdout, NULL, _IOLBF, 0);

    printf("READY %ld %" PRIu64 " %" PRIu64 "\n",
           (long)getpid(), slot, cpu);

    char line[256];

    while (fgets(line, sizeof(line), stdin) != NULL) {
        char command[24] = {0};
        char arg1[40] = {0};
        char arg2[40] = {0};
        char extra[2] = {0};

        int count = sscanf(
            line,
            "%23s %39s %39s %1s",
            command,
            arg1,
            arg2,
            extra
        );

        if (count <= 0) {
            continue;
        }

        if (count == 1 && strcmp(command, "PING") == 0) {
            puts("PONG");
            continue;
        }

        if (count == 1 && strcmp(command, "QUIT") == 0) {
            puts("BYE");
            return EXIT_SUCCESS;
        }

        if (count == 2 && strcmp(command, "PIN") == 0) {
            uint64_t new_cpu;

            if (!parse_number(arg1, &new_cpu) ||
                !pin_to_cpu(new_cpu)) {
                puts("ERR invalid-cpu");
                continue;
            }

            cpu = new_cpu;
            printf("PINNED %" PRIu64 "\n", cpu);
            continue;
        }

        if (count == 2 && strcmp(command, "WARM_CALLS") == 0) {
            uint64_t calls;
            if (!parse_number(arg1, &calls) || calls == 0 ||
                calls > MAX_WARM_CALLS) {
                puts("ERR invalid-call-count");
                continue;
            }
            uint64_t started = monotonic_ns();
            for (uint64_t i = 0; i < calls; ++i) {
                active_job();
            }
            printf("WARMED %" PRIu64 " %" PRIu64 "\n",
                   calls, monotonic_ns() - started);
            continue;
        }

        if (count == 2 && strcmp(command, "WARM") == 0) {
            uint64_t duration;

            if (!parse_number(arg1, &duration) ||
                duration == 0 ||
                duration > MAX_DURATION_MS) {
                puts("ERR invalid-duration");
                continue;
            }

            RunResult result = execute_for_ms(duration);

            printf("WARMED %" PRIu64 " %" PRIu64 "\n",
                   result.calls, result.elapsed_ns);
            continue;
        }

        if (count == 3 && strcmp(command, "RUN_AT") == 0) {
            uint64_t start_ns;
            uint64_t duration;

            if (!parse_number(arg1, &start_ns) ||
                !parse_number(arg2, &duration) ||
                duration == 0 ||
                duration > MAX_DURATION_MS) {
                puts("ERR invalid-run");
                continue;
            }

            /*
             * Start must be sufficiently in the future.
             * Otherwise simultaneous SMT start is unreliable.
             */
            uint64_t now = monotonic_ns();

            if (start_ns < now + 20000000ULL) {
                puts("ERR start-time-too-soon");
                continue;
            }

            if (!sleep_until(start_ns)) {
                puts("ERR clock-sleep-failed");
                continue;
            }

            uint64_t actual_start = monotonic_ns();
            uint64_t lateness_ns = actual_start - start_ns;

            RunResult result = execute_for_ms(duration);

            printf(
                "DONE %" PRIu64 " %" PRIu64 " %" PRIu64 "\n",
                result.calls,
                result.elapsed_ns,
                lateness_ns
            );

            continue;
        }

        puts("ERR unknown-command");
    }

    return EXIT_SUCCESS;
}
