#include <symphony.h>

/* ========================================================================= */
/* Configuration                                                             */
/* ========================================================================= */

#define SCREEN_SETTING 255u
#define WIDTH       (4u * (SCREEN_SETTING + 1u))
#define HEIGHT      (3u * (SCREEN_SETTING + 1u))
#define PIXEL_COUNT (WIDTH * HEIGHT)
#define ELEMENT_COUNT WIDTH
#define RANDOM_SEED 0x12345678u

#define CEIL_LOG2(n)                       \
    ((n) <= 1u          ? 0u  :            \
     (n) <= 2u          ? 1u  :            \
     (n) <= 4u          ? 2u  :            \
     (n) <= 8u          ? 3u  :            \
     (n) <= 16u         ? 4u  :            \
     (n) <= 32u         ? 5u  :            \
     (n) <= 64u         ? 6u  :            \
     (n) <= 128u        ? 7u  :            \
     (n) <= 256u        ? 8u  :            \
     (n) <= 512u        ? 9u  :            \
     (n) <= 1024u       ? 10u : 11u)

#define QUICKSORT_STACK_SIZE CEIL_LOG2(ELEMENT_COUNT)

/*
 * 1:
 *     Use fractional coverage for the top pixel of each bar.
 *
 * 0:
 *     Traditional integer-height bars.
 */
#define ANTIALIAS_TOP 1

/* ========================================================================= */
/* Colors                                                                    */
/* ========================================================================= */

#define COLOR_BACKGROUND 0x00000000u
#define COLOR_NORMAL     0xFFFFFFFFu
#define COLOR_SCAN       0xFF404000u
#define COLOR_BOUNDARY   0x40C0FF00u
#define COLOR_PIVOT      0xFFD02000u
#define COLOR_SWAP       0x40FF6000u
#define COLOR_FINALIZED  0xFFFF0000u
#define COLOR_COMPLETE   0x40FF4000u

/* ========================================================================= */
/* Constants                                                                 */
/* ========================================================================= */

#define NO_INDEX 0xFFFFFFFFu

/* ========================================================================= */
/* Data                                                                      */
/* ========================================================================= */

static unsigned int values[ELEMENT_COUNT];
static unsigned int framebuffer[2][PIXEL_COUNT];

#define FINALIZED_WORD_COUNT ((ELEMENT_COUNT + 31u) / 32u)
static unsigned int finalized[FINALIZED_WORD_COUNT];

/* ========================================================================= */
/* Anti-aliasing lookup tables                                               */
/* ========================================================================= */

#if ANTIALIAS_TOP
static unsigned int aa_normal[256];
static unsigned int aa_scan[256];
static unsigned int aa_boundary[256];
static unsigned int aa_pivot[256];
static unsigned int aa_swap[256];

static unsigned int scale_color(
    unsigned int color,
    unsigned int coverage
)
{
    unsigned int r;
    unsigned int g;
    unsigned int b;
    r =
        ((color >> 24) & 255u)
        * coverage
        >> 8;
    g =
        ((color >> 16) & 255u)
        * coverage
        >> 8;
    b =
        ((color >> 8) & 255u)
        * coverage
        >> 8;
    return
          (r << 24)
        | (g << 16)
        | (b << 8);
}

static void initialize_aa_table(
    unsigned int *table,
    unsigned int color
)
{
    unsigned int i;
    i = 0u;
    while (i < 256u) {
        table[i] =
            scale_color(
                color,
                i
            );
        i += 1u;
    }
}

static void initialize_aa(void)
{
    initialize_aa_table(
        aa_normal,
        COLOR_NORMAL
    );
    initialize_aa_table(
        aa_scan,
        COLOR_SCAN
    );
    initialize_aa_table(
        aa_boundary,
        COLOR_BOUNDARY
    );
    initialize_aa_table(
        aa_pivot,
        COLOR_PIVOT
    );
    initialize_aa_table(
        aa_swap,
        COLOR_SWAP
    );
}

static unsigned int partial_color(
    unsigned int color,
    unsigned int coverage
)
{
    if (color == COLOR_NORMAL)
        return aa_normal[coverage];
    if (color == COLOR_SCAN)
        return aa_scan[coverage];
    if (color == COLOR_BOUNDARY)
        return aa_boundary[coverage];
    if (color == COLOR_PIVOT)
        return aa_pivot[coverage];
    if (color == COLOR_SWAP)
        return aa_swap[coverage];
    return scale_color(
        color,
        coverage
    );
}

#endif

/* ========================================================================= */
/* RNG                                                                       */
/* ========================================================================= */

static unsigned int rng_state = RANDOM_SEED;

static unsigned int xorshift32(void)
{
    unsigned int x;
    x = rng_state;
    x ^= x << 13;
    x ^= x >> 17;
    x ^= x << 5;
    rng_state = x;
    return x;
}

/* ========================================================================= */
/* Array initialization                                                      */
/* ========================================================================= */

static void initialize_values(void)
{
    unsigned int i;
    i = 0u;
    while (i < ELEMENT_COUNT) {
        values[i] =
            i + 1u;
        i += 1u;
    }
}

static void shuffle_values(void)
{
    unsigned int i;
    unsigned int j;
    unsigned int tmp;
    i =
        ELEMENT_COUNT - 1u;
    while (i > 0u) {
        j =
            xorshift32()
            % (i + 1u);
        tmp =
            values[i];
        values[i] =
            values[j];
        values[j] =
            tmp;
        i -= 1u;
    }
}

/* ========================================================================= */
/* Rendering                                                                 */
/* ========================================================================= */

static void draw_column(
    unsigned int *buffer,
    unsigned int x,
    unsigned int color
)
{
    unsigned int y;
    unsigned int offset;

#if ANTIALIAS_TOP
    unsigned int scaled;
    unsigned int height;
    unsigned int fraction;
    unsigned int first_full_row;

    /*
     * Height in Q8 fixed point.
     *
     * Example:
     *
     *     123.75 pixels
     *
     * becomes:
     *
     *     height   = 123
     *     fraction = 192
     */

    scaled =
        (
            values[x]
            * HEIGHT
            * 256u
        )
        / WIDTH;
    height =
        scaled >> 8;
    fraction =
        scaled & 255u;
    first_full_row =
        HEIGHT - height;
    y =
        0u;
    offset =
        x;

    /*
     * Black region above bar.
     *
     * If there is a fractional pixel, leave one row immediately
     * above the fully covered region for it.
     */

    if (fraction != 0u) {
        while (
            y
            <
            first_full_row - 1u
        ) {
            buffer[offset] =
                COLOR_BACKGROUND;
            offset += WIDTH;
            y += 1u;
        }

        /*
         * Fractionally covered top pixel.
         */

        buffer[offset] =
            partial_color(
                color,
                fraction
            );
        offset += WIDTH;
        y += 1u;
    }
    else {
        while (y < first_full_row) {
            buffer[offset] =
                COLOR_BACKGROUND;
            offset += WIDTH;
            y += 1u;
        }
    }

    /*
     * Fully covered pixels.
     */

    while (y < HEIGHT) {
        buffer[offset] =
            color;
        offset += WIDTH;
        y += 1u;
    }

#else
    unsigned int height;
    height =
        (
            values[x]
            * HEIGHT
        )
        / WIDTH;
    y =
        0u;
    offset =
        x;
    while (
        y
        <
        HEIGHT - height
    ) {
        buffer[offset] =
            COLOR_BACKGROUND;
        offset += WIDTH;
        y += 1u;
    }

    while (y < HEIGHT) {
        buffer[offset] =
            color;
        offset += WIDTH;
        y += 1u;
    }

#endif
}

static void draw_all(
    unsigned int *buffer
)
{
    unsigned int x;
    x =
        0u;
    while (x < ELEMENT_COUNT) {
        draw_column(
            buffer,
            x,
            COLOR_NORMAL
        );
        x += 1u;
    }
}

/* ========================================================================= */
/* Finalized positions                                                       */
/* ========================================================================= */

static unsigned int is_finalized(
    unsigned int index
)
{
    unsigned int word;
    unsigned int mask;

    word = index >> 5;
    mask = 1u << (index & 31u);

    return
        (finalized[word] & mask)
        != 0u;
}

static unsigned int base_color(
    unsigned int index
)
{
    if (is_finalized(index))
        return COLOR_FINALIZED;

    return COLOR_NORMAL;
}

static void mark_finalized(
    unsigned int index
)
{
    unsigned int word;
    unsigned int mask;

    word = index >> 5;
    mask = 1u << (index & 31u);

    if ((finalized[word] & mask) != 0u)
        return;

    finalized[word] |= mask;

    /*
     * Keep both framebuffers synchronized. A finalized bar is now part of
     * the persistent base image, not a temporary highlight.
     */
    draw_column(
        framebuffer[0],
        index,
        COLOR_FINALIZED
    );

    draw_column(
        framebuffer[1],
        index,
        COLOR_FINALIZED
    );
}


/* ========================================================================= */
/* Double buffering                                                          */
/* ========================================================================= */

static unsigned int back_buffer;
/*
 * Each framebuffer remembers the highlights that were present the last
 * time it was displayed.
 */

static unsigned int previous_highlight[2][3];

/* ========================================================================= */
/* Visualization                                                             */
/* ========================================================================= */

static void clear_previous_highlights(
    unsigned int buffer_index
)
{
    unsigned int i;
    unsigned int x;
    i =
        0u;
    while (i < 3u) {
        x =
            previous_highlight[
                buffer_index
            ][
                i
            ];
        if (x != NO_INDEX) {
            draw_column(
                framebuffer[
                    buffer_index
                ],
                x,
                base_color(x)
            );
        }

        i += 1u;
    }
}

static void draw_highlight(
    unsigned int buffer_index,
    unsigned int index,
    unsigned int color
)
{
    if (index == NO_INDEX)
        return;
    draw_column(
        framebuffer[
            buffer_index
        ],
        index,
        color
    );
}

static void visualize(
    unsigned int h0,
    unsigned int c0,
    unsigned int h1,
    unsigned int c1,
    unsigned int h2,
    unsigned int c2,
    unsigned int changed0,
    unsigned int changed1
)
{
    unsigned int buffer;
    buffer =
        back_buffer;

    /*
     * Remove highlights left over from the previous time this buffer
     * was displayed.
     */

    clear_previous_highlights(
        buffer
    );

    /*
     * Synchronize columns whose values changed.
     */

    if (changed0 != NO_INDEX) {
        draw_column(
            framebuffer[buffer],
            changed0,
            base_color(changed0)
        );
    }

    if (
        changed1 != NO_INDEX
        &&
        changed1 != changed0
    ) {
        draw_column(
            framebuffer[buffer],
            changed1,
            base_color(changed1)
        );
    }

    /*
     * Draw current highlights.
     *
     * Later highlights have priority when indices overlap.
     */

    if (
        h0 != NO_INDEX
        &&
        h0 != h1
        &&
        h0 != h2
    ) {
        draw_highlight(
            buffer,
            h0,
            c0
        );
    }

    if (
        h1 != NO_INDEX
        &&
        h1 != h2
    ) {
        draw_highlight(
            buffer,
            h1,
            c1
        );
    }

    if (h2 != NO_INDEX) {
        draw_highlight(
            buffer,
            h2,
            c2
        );
    }

    /*
     * Remember what this particular framebuffer now contains.
     */

    previous_highlight[buffer][0] =
        h0;
    previous_highlight[buffer][1] =
        h1;
    previous_highlight[buffer][2] =
        h2;

    /*
     * Present completed buffer.
     */

    screen(
        1u,
        (unsigned int)
        framebuffer[buffer]
    );

    /*
     * Swap buffers.
     */

    back_buffer ^=
        1u;
}

/* ========================================================================= */
/* Quicksort partition                                                       */
/* ========================================================================= */

static unsigned int partition(
    unsigned int low,
    unsigned int high
)
{
    unsigned int pivot;
    unsigned int i;
    unsigned int j;
    unsigned int tmp;
    pivot =
        values[high];
    i =
        low;
    j =
        low;
    while (j < high) {

        /*
         * Current comparison:
         *
         * red    = j
         * cyan   = boundary
         * orange = pivot
         */

        visualize(
            j,
            COLOR_SCAN,
            i,
            COLOR_BOUNDARY,
            high,
            COLOR_PIVOT,
            NO_INDEX,
            NO_INDEX
        );
        if (values[j] < pivot) {
            if (i != j) {

                /*
                 * Show impending swap.
                 */

                visualize(
                    i,
                    COLOR_SWAP,
                    j,
                    COLOR_SWAP,
                    high,
                    COLOR_PIVOT,
                    NO_INDEX,
                    NO_INDEX
                );
                tmp =
                    values[i];
                values[i] =
                    values[j];
                values[j] =
                    tmp;

                /*
                 * Show result of swap.
                 */

                visualize(
                    i,
                    COLOR_SWAP,
                    j,
                    COLOR_SWAP,
                    high,
                    COLOR_PIVOT,
                    i,
                    j
                );
            }

            i += 1u;
        }

        j += 1u;
    }

    /*
     * Put pivot in its final position.
     */

    if (i != high) {
        visualize(
            i,
            COLOR_SWAP,
            high,
            COLOR_SWAP,
            NO_INDEX,
            COLOR_NORMAL,
            NO_INDEX,
            NO_INDEX
        );
        tmp =
            values[i];
        values[i] =
            values[high];
        values[high] =
            tmp;
        visualize(
            i,
            COLOR_PIVOT,
            high,
            COLOR_SWAP,
            NO_INDEX,
            COLOR_NORMAL,
            i,
            high
        );
    }
    else {
        visualize(
            high,
            COLOR_PIVOT,
            NO_INDEX,
            COLOR_NORMAL,
            NO_INDEX,
            COLOR_NORMAL,
            NO_INDEX,
            NO_INDEX
        );
    }

    return i;
}

/* ========================================================================= */
/* Quicksort                                                                 */
/* ========================================================================= */

static void quicksort(void)
{
    static unsigned int stack_low[QUICKSORT_STACK_SIZE];
    static unsigned int stack_high[QUICKSORT_STACK_SIZE];

    unsigned int stack_size;
    unsigned int low;
    unsigned int high;
    unsigned int pivot;

    unsigned int left_size;
    unsigned int right_size;

    stack_size = 0u;

    low = 0u;
    high = ELEMENT_COUNT - 1u;

    if (ELEMENT_COUNT == 1u) {
        mark_finalized(0u);
        return;
    }

    while (1) {
        /*
         * Work directly on one partition until it becomes trivial.
         */
        while (low < high) {
            pivot = partition(low, high);

            left_size = pivot - low;
            right_size = high - pivot;

            /*
             * partition() puts the pivot in its final sorted position.
             * A one-element side partition is also already complete.
             */
            mark_finalized(pivot);

            if (left_size == 1u)
                mark_finalized(low);

            if (right_size == 1u)
                mark_finalized(high);

            /*
             * Continue with the smaller partition.
             * Save the larger one for later.
             */
            if (left_size < right_size) {
                /*
                 * Push right partition.
                 */
                if (pivot + 1u < high) {
                    stack_low[stack_size] = pivot + 1u;
                    stack_high[stack_size] = high;
                    stack_size += 1u;
                }

                /*
                 * Continue immediately with left partition.
                 */
                if (pivot == 0u)
                    break;

                high = pivot - 1u;
            }
            else {
                /*
                 * Push left partition.
                 */
                if (pivot > low + 1u) {
                    stack_low[stack_size] = low;
                    stack_high[stack_size] = pivot - 1u;
                    stack_size += 1u;
                }

                /*
                 * Continue immediately with right partition.
                 */
                low = pivot + 1u;
            }
        }

        if (stack_size == 0u)
            break;

        stack_size -= 1u;

        low = stack_low[stack_size];
        high = stack_high[stack_size];
    }
}

/* ========================================================================= */
/* Completion                                                                */
/* ========================================================================= */

static void completion_green(void)
{
    unsigned int x;
    unsigned int buffer;

    /*
     * At this point quicksort has finalized every position. Draw one complete
     * green frame into the hidden buffer, then present it.
     */
    buffer = back_buffer;
    x = 0u;

    while (x < ELEMENT_COUNT) {
        draw_column(
            framebuffer[buffer],
            x,
            COLOR_COMPLETE
        );

        x += 1u;
    }

    screen(
        1u,
        (unsigned int)
        framebuffer[buffer]
    );
}


/* ========================================================================= */
/* Main                                                                      */
/* ========================================================================= */

int main(void)
{

#if ANTIALIAS_TOP

    /*
     * Build coverage-color LUTs once.
     *
     * Runtime bar drawing then needs no RGB multiplication.
     */

    initialize_aa();

#endif
    initialize_values();
    shuffle_values();

    /*
     * Both buffers start from the exact same shuffled array.
     *
     * Every bar is white.
     */

    draw_all(
        framebuffer[0]
    );
    draw_all(
        framebuffer[1]
    );

    /*
     * Neither buffer initially contains highlights.
     */

    previous_highlight[0][0] =
        NO_INDEX;
    previous_highlight[0][1] =
        NO_INDEX;
    previous_highlight[0][2] =
        NO_INDEX;
    previous_highlight[1][0] =
        NO_INDEX;
    previous_highlight[1][1] =
        NO_INDEX;
    previous_highlight[1][2] =
        NO_INDEX;

    /*
     * framebuffer[0] starts visible.
     */

    screen(
        1u,
        (unsigned int)
        framebuffer[0]
    );
    screen(
        2u,
        SCREEN_SETTING
    );
    screen(
        0u,
        3u
    );

    /*
     * framebuffer[1] starts hidden.
     */

    back_buffer =
        1u;
    quicksort();

    /*
     * Every position is yellow once quicksort knows it is final.
     * Transition the completed array to green.
     */
    completion_green();
    while (1) {
    }

    return 0;
}
