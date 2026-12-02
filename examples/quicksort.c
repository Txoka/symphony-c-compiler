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

struct ColumnState {
    unsigned int height_quarters;
    unsigned int color;
};

/* Each buffer has its own history. Zero height represents an untouched column. */
static struct ColumnState rendered_columns[2][ELEMENT_COUNT];

#define FINALIZED_WORD_COUNT ((ELEMENT_COUNT + 31u) / 32u)
static unsigned int finalized[FINALIZED_WORD_COUNT];

/* xorshift32 state shared by the shuffle. */
static unsigned int rng_state = RANDOM_SEED;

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
    unsigned int length = ELEMENT_COUNT;
    unsigned int state = rng_state;

    while (length > 1u) {
        unsigned int remainder;
        unsigned int divisor;
        unsigned int saved;
        unsigned int last = length - 1u;

        state ^= state << 13;
        state ^= state >> 17;
        state ^= state << 5;

        /* On Symphony there is no hardware remainder. Align the positive
         * divisor before subtracting. The half-width bound avoids overflow. */
        remainder = state;
        if (remainder >= length) {
            unsigned int half = remainder >> 1;
            divisor = length;
            while (divisor <= half)
                divisor <<= 1;
            do {
                if (remainder >= divisor)
                    remainder -= divisor;
                divisor >>= 1;
            } while (divisor >= length);
        }

        saved = values[last];
        values[last] = values[remainder];
        values[remainder] = saved;
        length = last;
    }

    rng_state = state;
}

/* ========================================================================= */
/* Rendering                                                                 */
/* ========================================================================= */

#if ANTIALIAS_TOP
/* Fractions are in quarters. Masks keep the packed RGB lanes independent. */
static unsigned int quarter_color(unsigned int color, unsigned int quarters)
{
    unsigned int quarter = (color >> 2) & 0x3F3F3F00u;
    unsigned int half;
    if (quarters == 1u)
        return quarter;

    half = (color >> 1) & 0x7F7F7F00u;
    if (quarters == 2u)
        return half;

    /* floor(3*c/4) is floor(c/2) + floor(c/4) plus one for c mod 4 == 3. */
    return half + quarter + (color & (color >> 1) & 0x01010100u);
}
#endif

/* The target uses 32-bit byte addresses. Keeping the cursor as an integer
 * lets it advance after the last store without forming an out-of-bounds
 * pointer, and exposes constant byte offsets directly to the backend. */
#define ROW_BYTES (WIDTH * 4u)

/* Power-of-two strides lower to shifts. Precompute other strides once
 * to avoid software multiplication in every column draw. */
#if (ROW_BYTES & (ROW_BYTES - 1u)) != 0
static unsigned int row_offsets[HEIGHT + 1u];
#define ROW_OFFSET(rows) (row_offsets[(rows)])
#else
#define ROW_OFFSET(rows) ((rows) * ROW_BYTES)
#endif

#if HEIGHT >= 128u
#define SOLID_BLOCK_ROWS 32u
#else
#define SOLID_BLOCK_ROWS 4u
#endif

/* Keep the address advancing through the unrolled fill. */
#define STORE_FOUR_ROWS(address, color) \
    do { \
        *(unsigned int *)(address) = (color); \
        (address) += ROW_BYTES; \
        *(unsigned int *)(address) = (color); \
        (address) += ROW_BYTES; \
        *(unsigned int *)(address) = (color); \
        (address) += ROW_BYTES; \
        *(unsigned int *)(address) = (color); \
        (address) += ROW_BYTES; \
    } while (0)

static void draw_column(
    unsigned int buffer,
    unsigned int x,
    unsigned int color
)
{
    /* HEIGHT/WIDTH is exactly 3/4 for every SCREEN_SETTING. */
    unsigned int value = values[x];
    unsigned int height_quarters = (value << 1) + value;
    struct ColumnState *columns = buffer ? rendered_columns[1] : rendered_columns[0];
    struct ColumnState *cached = &columns[x];
    unsigned int old_height = cached->height_quarters;

    if (old_height == height_quarters) {
        if (cached->color == color)
            return;
    }

    cached->height_quarters = height_quarters;
    cached->color = color;

    unsigned int full_rows = height_quarters >> 2;
#if ANTIALIAS_TOP
    unsigned int covered_rows = (height_quarters + 3u) >> 2;
    unsigned int old_covered_rows = (old_height + 3u) >> 2;
#else
    unsigned int covered_rows = full_rows;
    unsigned int old_covered_rows = old_height >> 2;
#endif
#if COLOR_BACKGROUND != 0
    /* Untouched columns need a full background fill for nonblack backgrounds. */
    if (old_height == 0u)
        old_covered_rows = HEIGHT;
#endif

    unsigned int *pixels = buffer ? framebuffer[1] : framebuffer[0];
    unsigned int end = (unsigned int)(pixels + x) + HEIGHT * ROW_BYTES;
    unsigned int top = end - ROW_OFFSET(covered_rows);

    /* Clear the rows exposed by a shrinking bar. */
    if (old_covered_rows > covered_rows) {
        unsigned int address = end - ROW_OFFSET(old_covered_rows);
        do {
            *(unsigned int *)address = COLOR_BACKGROUND;
            address += ROW_BYTES;
        } while (address != top);
    }

#if ANTIALIAS_TOP
    unsigned int quarters = height_quarters & 3u;
    if (quarters != 0u) {
        *(unsigned int *)top = quarter_color(color, quarters);
        top += ROW_BYTES;
    }
#endif

    unsigned int tail_end = top + ROW_OFFSET(full_rows & (SOLID_BLOCK_ROWS - 1u));
    if (top != tail_end) {
        do {
            *(unsigned int *)top = color;
            top += ROW_BYTES;
        } while (top != tail_end);
    }

    /* Unroll the solid fill to amortize the loop branch. */
    if (top != end) {
        do {
            STORE_FOUR_ROWS(top, color);
#if SOLID_BLOCK_ROWS == 32u
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
#endif
        } while (top != end);
    }
}

#undef STORE_FOUR_ROWS

static void draw_all(unsigned int buffer)
{
    for (unsigned int x = 0u; x < ELEMENT_COUNT; x += 1u)
        draw_column(buffer, x, COLOR_NORMAL);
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
        0u,
        index,
        COLOR_FINALIZED
    );

    draw_column(
        1u,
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

static void restore_if_visible(
    unsigned int buffer,
    unsigned int index,
    unsigned int h0,
    unsigned int h1,
    unsigned int h2
)
{
    if (index == NO_INDEX)
        return;
    if (index == h0)
        return;
    if (index == h1)
        return;
    if (index == h2)
        return;

    draw_column(buffer, index, base_color(index));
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
    unsigned int buffer = back_buffer;
    unsigned int *pixels = framebuffer[0];
    unsigned int *previous = previous_highlight[0];

    if (buffer != 0u) {
        pixels = framebuffer[1];
        previous = previous_highlight[1];
    }

    /* The pending highlights take precedence over a restored base color. */
    for (unsigned int i = 0u; i < 3u; i += 1u)
        restore_if_visible(buffer, previous[i], h0, h1, h2);
    restore_if_visible(buffer, changed0, h0, h1, h2);
    if (changed1 != changed0)
        restore_if_visible(buffer, changed1, h0, h1, h2);

    /* Later highlights have priority when indices overlap. */
    if (h0 != NO_INDEX && h0 != h1 && h0 != h2)
        draw_column(buffer, h0, c0);
    if (h1 != NO_INDEX && h1 != h2)
        draw_column(buffer, h1, c1);
    if (h2 != NO_INDEX)
        draw_column(buffer, h2, c2);

    /*
     * Remember what this particular framebuffer now contains.
     */

    previous[0] = h0;
    previous[1] = h1;
    previous[2] = h2;

    /*
     * Present completed buffer.
     */

    screen(
        1u,
        (unsigned int)
        pixels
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
    unsigned int *pixels;

    /*
     * At this point quicksort has finalized every position. Draw one complete
     * green frame into the hidden buffer, then present it.
     */
    unsigned int buffer = back_buffer;
    pixels = buffer ? framebuffer[1] : framebuffer[0];
    x = 0u;

    while (x < ELEMENT_COUNT) {
        draw_column(
            buffer,
            x,
            COLOR_COMPLETE
        );

        x += 1u;
    }

    screen(
        1u,
        (unsigned int)
        pixels
    );
}


/* ========================================================================= */
/* Main                                                                      */
/* ========================================================================= */

int main(void)
{

    initialize_values();
    shuffle_values();

#if (ROW_BYTES & (ROW_BYTES - 1u)) != 0
    unsigned int offset = 0u;
    for (unsigned int row = 0u; row <= HEIGHT; row += 1u) {
        row_offsets[row] = offset;
        offset += ROW_BYTES;
    }
#endif

    /*
     * Both buffers start from the exact same shuffled array.
     *
     * Every bar is white.
     */

    draw_all(0u);
    draw_all(1u);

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
