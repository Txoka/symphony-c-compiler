#include <symphony.h>

/* ========================================================================= */
/* Configuration                                                             */
/* ========================================================================= */

#ifdef QUICKSORT_FIXED_SCREEN_SETTING
#undef SCREEN_SETTING
#define SCREEN_SETTING QUICKSORT_FIXED_SCREEN_SETTING
typedef unsigned char bar_value;
#else
#ifndef SCREEN_SETTING
#define SCREEN_SETTING 255u
#endif
#ifndef QUICKSORT_VALUE_TYPE
#define QUICKSORT_VALUE_TYPE unsigned short
#endif
typedef QUICKSORT_VALUE_TYPE bar_value;

#endif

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

#define NO_INDEX ELEMENT_COUNT

/* ========================================================================= */
/* Data                                                                      */
/* ========================================================================= */

#if defined(QUICKSORT_FIXED_SCREEN_SETTING) && SCREEN_SETTING == 62u
/* Precomputed xorshift32 Fisher–Yates shuffle, seed 84435. */
static bar_value values[ELEMENT_COUNT] = {
    90, 3, 193, 29, 176, 218, 241, 25, 201, 85, 97, 167, 17, 1, 61, 166,
    235, 5, 227, 162, 244, 211, 12, 92, 225, 54, 68, 178, 23, 100, 59, 165,
    105, 4, 41, 104, 215, 35, 62, 11, 37, 182, 16, 21, 152, 75, 154, 195,
    136, 9, 250, 141, 83, 175, 82, 7, 53, 158, 76, 8, 36, 15, 192, 86,
    210, 135, 122, 6, 231, 119, 200, 66, 138, 133, 93, 219, 89, 151, 125, 196,
    69, 18, 252, 30, 236, 57, 22, 101, 10, 130, 20, 28, 230, 103, 184, 222,
    128, 124, 13, 163, 168, 51, 33, 142, 109, 63, 56, 161, 129, 131, 32, 247,
    38, 149, 110, 45, 170, 233, 80, 137, 164, 191, 189, 251, 179, 248, 52, 214,
    169, 183, 155, 203, 159, 190, 239, 77, 160, 116, 132, 234, 172, 181, 205, 118,
    111, 147, 108, 46, 67, 187, 221, 249, 194, 216, 47, 31, 153, 70, 209, 232,
    94, 123, 117, 217, 42, 208, 224, 14, 81, 115, 73, 173, 245, 71, 19, 134,
    72, 112, 174, 91, 139, 78, 65, 87, 24, 226, 39, 50, 113, 120, 140, 43,
    202, 177, 114, 206, 213, 240, 84, 150, 237, 204, 95, 96, 212, 2, 148, 126,
    180, 186, 27, 55, 40, 107, 188, 99, 64, 88, 127, 197, 156, 207, 58, 102,
    145, 98, 60, 157, 171, 146, 242, 48, 144, 49, 199, 223, 220, 34, 228, 229,
    243, 143, 246, 74, 44, 185, 238, 26, 121, 106, 198, 79,
};
#elif defined(QUICKSORT_FIXED_SCREEN_SETTING) && SCREEN_SETTING == 32u
/* Precomputed xorshift32 Fisher–Yates shuffle, seed 40343. */
static bar_value values[ELEMENT_COUNT] = {
    60, 109, 1, 101, 127, 71, 74, 59, 105, 31, 69, 3, 108, 53, 130, 30,
    95, 25, 2, 58, 14, 41, 63, 84, 75, 34, 33, 7, 126, 46, 125, 111,
    65, 110, 103, 112, 106, 102, 96, 89, 5, 118, 50, 73, 10, 86, 104, 51,
    93, 11, 68, 97, 61, 45, 28, 18, 43, 119, 124, 123, 39, 67, 76, 116,
    72, 40, 37, 83, 113, 38, 56, 90, 88, 21, 16, 36, 17, 27, 20, 81,
    85, 114, 19, 91, 57, 70, 66, 13, 80, 42, 78, 62, 64, 26, 15, 44,
    22, 55, 98, 131, 35, 107, 82, 99, 128, 94, 100, 54, 47, 92, 115, 132,
    120, 9, 12, 6, 8, 122, 77, 32, 87, 52, 48, 4, 79, 129, 117, 29,
    121, 49, 24, 23,
};
#elif defined(QUICKSORT_FIXED_SCREEN_SETTING) && SCREEN_SETTING == 16u
/* Precomputed xorshift32 Fisher–Yates shuffle, seed 42783. */
static bar_value values[ELEMENT_COUNT] = {
    9, 31, 16, 42, 36, 24, 51, 44, 62, 34, 43, 66, 25, 39, 29, 46,
    5, 30, 63, 17, 13, 61, 20, 52, 4, 8, 37, 19, 50, 32, 38, 64,
    57, 56, 59, 10, 53, 47, 14, 33, 3, 55, 22, 21, 18, 58, 45, 1,
    6, 2, 60, 40, 49, 12, 15, 7, 26, 54, 48, 23, 35, 28, 41, 67,
    65, 11, 68, 27,
};
#elif SCREEN_SETTING == 64u
/* Precomputed Fisher–Yates permutation. */
static bar_value values[ELEMENT_COUNT] = {
    68, 62, 135, 199, 190, 21, 51, 198, 76, 254, 244, 4, 219, 157, 39, 34,
    5, 185, 255, 224, 173, 12, 29, 7, 123, 46, 105, 101, 158, 142, 155, 96,
    223, 91, 129, 52, 245, 112, 164, 182, 218, 215, 100, 228, 71, 152, 153, 86,
    202, 240, 25, 163, 103, 102, 84, 227, 169, 117, 133, 120, 72, 222, 203, 38,
    154, 186, 213, 58, 45, 226, 217, 209, 54, 225, 26, 160, 180, 75, 67, 139,
    172, 113, 110, 260, 43, 258, 214, 83, 2, 141, 236, 10, 216, 14, 18, 97,
    212, 37, 170, 151, 22, 32, 145, 33, 24, 8, 106, 192, 248, 42, 82, 239,
    128, 66, 247, 194, 44, 74, 17, 57, 47, 93, 197, 87, 50, 48, 36, 121,
    15, 119, 249, 6, 90, 242, 85, 178, 79, 175, 111, 238, 181, 208, 28, 107,
    127, 77, 211, 140, 146, 78, 95, 183, 177, 118, 59, 53, 114, 69, 134, 250,
    162, 235, 241, 237, 143, 174, 138, 159, 246, 92, 70, 220, 136, 257, 27, 253,
    116, 230, 144, 9, 156, 204, 193, 188, 243, 221, 1, 207, 13, 252, 81, 229,
    161, 11, 179, 132, 150, 125, 64, 89, 259, 80, 184, 131, 201, 231, 61, 94,
    251, 148, 130, 122, 124, 23, 232, 126, 176, 56, 30, 234, 187, 195, 99, 205,
    200, 19, 166, 168, 210, 165, 55, 149, 206, 63, 256, 147, 167, 233, 189, 16,
    104, 196, 65, 115, 73, 191, 40, 41, 109, 171, 20, 108, 88, 60, 3, 137,
    31, 35, 49, 98,
};
#elif SCREEN_SETTING == 255u
static bar_value values[ELEMENT_COUNT] = {
    504, 706, 227, 810, 576, 755, 276, 510, 119, 452, 637, 819, 313, 816, 432, 343,
    191, 469, 270, 873, 376, 534, 788, 35, 446, 946, 235, 1014, 588, 742, 240, 135,
    985, 341, 736, 934, 459, 125, 436, 554, 895, 223, 388, 421, 107, 572, 330, 670,
    458, 644, 430, 297, 911, 642, 249, 900, 397, 713, 274, 771, 661, 765, 770, 522,
    1015, 34, 898, 583, 975, 871, 747, 27, 707, 372, 927, 347, 721, 114, 830, 406,
    243, 129, 171, 161, 999, 888, 24, 305, 64, 875, 319, 168, 936, 152, 508, 778,
    734, 288, 396, 738, 257, 693, 671, 518, 116, 797, 115, 336, 369, 557, 33, 752,
    360, 74, 315, 912, 845, 594, 175, 740, 970, 466, 556, 590, 162, 8, 645, 101,
    104, 43, 252, 943, 96, 9, 62, 480, 858, 532, 996, 14, 291, 184, 353, 890,
    715, 497, 403, 989, 156, 310, 417, 906, 853, 769, 805, 483, 148, 751, 419, 205,
    536, 647, 91, 804, 859, 258, 565, 487, 36, 696, 209, 611, 803, 285, 604, 939,
    167, 3, 316, 882, 879, 423, 259, 1012, 279, 555, 311, 31, 61, 245, 256, 294,
    654, 777, 712, 6, 783, 499, 613, 954, 164, 49, 20, 144, 533, 139, 627, 434,
    869, 544, 826, 979, 374, 866, 618, 812, 694, 749, 697, 733, 38, 926, 988, 301,
    848, 560, 375, 795, 582, 371, 333, 364, 758, 541, 636, 87, 105, 355, 726, 932,
    71, 412, 735, 728, 94, 331, 296, 179, 800, 248, 548, 234, 828, 308, 744, 88,
    801, 1013, 180, 224, 872, 609, 782, 488, 193, 501, 255, 448, 212, 7, 18, 281,
    261, 562, 629, 780, 773, 802, 217, 103, 196, 619, 833, 653, 547, 486, 692, 667,
    426, 794, 1022, 280, 314, 903, 410, 581, 237, 260, 136, 824, 612, 542, 846, 666,
    878, 391, 750, 953, 90, 575, 984, 132, 77, 746, 574, 304, 601, 552, 796, 2,
    573, 930, 815, 1004, 153, 302, 695, 474, 16, 933, 439, 19, 563, 904, 37, 665,
    326, 768, 599, 580, 328, 974, 481, 431, 323, 400, 189, 95, 919, 818, 731, 334,
    835, 48, 743, 598, 349, 278, 634, 966, 299, 324, 429, 511, 254, 29, 929, 23,
    664, 787, 93, 614, 725, 700, 393, 813, 30, 402, 708, 26, 540, 13, 520, 691,
    990, 22, 968, 861, 32, 570, 615, 928, 876, 173, 657, 517, 85, 703, 640, 860,
    568, 58, 485, 250, 232, 811, 265, 335, 467, 151, 909, 793, 737, 157, 52, 271,
    679, 870, 596, 982, 422, 705, 698, 1001, 855, 506, 963, 539, 287, 73, 225, 386,
    981, 893, 839, 881, 246, 600, 472, 897, 1019, 468, 832, 720, 537, 140, 418, 799,
    98, 230, 166, 739, 817, 451, 922, 356, 25, 760, 851, 940, 126, 643, 896, 366,
    639, 380, 722, 182, 414, 668, 221, 603, 672, 680, 238, 745, 516, 1007, 1009, 272,
    546, 589, 814, 993, 65, 592, 889, 178, 147, 957, 699, 207, 965, 687, 81, 66,
    461, 681, 228, 938, 306, 204, 100, 806, 435, 867, 606, 449, 339, 709, 651, 215,
    956, 492, 529, 425, 262, 440, 484, 978, 655, 585, 332, 885, 854, 490, 84, 762,
    551, 998, 102, 776, 170, 683, 368, 677, 169, 868, 351, 216, 390, 99, 1021, 791,
    704, 321, 17, 756, 831, 218, 834, 626, 165, 263, 427, 267, 190, 997, 352, 188,
    200, 967, 732, 669, 428, 174, 72, 42, 905, 247, 214, 433, 47, 121, 183, 685,
    1016, 404, 298, 50, 361, 266, 628, 674, 621, 1005, 500, 686, 241, 176, 754, 309,
    931, 593, 980, 86, 498, 512, 1023, 477, 972, 921, 108, 986, 892, 964, 453, 836,
    284, 571, 955, 995, 959, 578, 365, 424, 917, 442, 325, 842, 543, 111, 377, 405,
    320, 591, 723, 779, 660, 300, 342, 937, 307, 827, 862, 798, 682, 808, 624, 465,
    387, 837, 220, 566, 68, 1010, 994, 527, 416, 949, 962, 761, 894, 149, 675, 80,
    70, 632, 192, 194, 444, 437, 76, 616, 822, 524, 741, 408, 478, 389, 992, 559,
    781, 118, 944, 185, 198, 821, 942, 515, 684, 856, 57, 916, 367, 701, 124, 656,
    78, 840, 908, 724, 961, 509, 244, 251, 445, 623, 689, 659, 883, 210, 67, 160,
    202, 28, 983, 550, 901, 1003, 282, 131, 915, 145, 825, 941, 820, 631, 295, 625,
    530, 924, 607, 918, 676, 507, 441, 460, 951, 292, 1024, 652, 213, 838, 1, 63,
    199, 503, 348, 528, 120, 757, 222, 549, 363, 714, 991, 913, 385, 359, 523, 345,
    337, 40, 338, 785, 521, 470, 158, 138, 774, 1017, 772, 39, 123, 264, 945, 229,
    177, 662, 658, 525, 350, 362, 159, 564, 673, 864, 887, 253, 935, 454, 923, 531,
    97, 394, 378, 283, 117, 587, 977, 290, 545, 82, 384, 663, 44, 973, 464, 413,
    717, 513, 710, 844, 226, 399, 112, 702, 5, 711, 354, 411, 275, 150, 476, 789,
    849, 1011, 786, 231, 950, 286, 358, 884, 482, 790, 910, 450, 491, 553, 407, 370,
    479, 952, 880, 608, 729, 236, 381, 438, 920, 457, 130, 303, 886, 505, 383, 69,
    41, 181, 133, 567, 775, 865, 852, 690, 357, 610, 60, 902, 633, 75, 969, 635,
    495, 638, 577, 197, 863, 971, 137, 767, 154, 496, 327, 329, 110, 420, 155, 759,
    493, 12, 535, 317, 15, 471, 219, 79, 208, 538, 764, 617, 318, 841, 874, 322,
    21, 494, 561, 56, 948, 473, 340, 475, 947, 766, 650, 127, 784, 823, 142, 688,
    558, 716, 10, 829, 312, 122, 51, 401, 239, 187, 1002, 46, 346, 143, 4, 718,
    641, 293, 646, 395, 502, 382, 597, 455, 602, 907, 976, 1018, 1006, 579, 273, 925,
    269, 203, 201, 141, 289, 519, 960, 605, 128, 526, 463, 268, 753, 1020, 211, 344,
    514, 379, 622, 489, 748, 648, 958, 55, 277, 109, 106, 630, 89, 242, 649, 398,
    462, 59, 456, 586, 807, 206, 186, 727, 792, 233, 899, 409, 415, 11, 730, 392,
    914, 83, 877, 45, 987, 1000, 857, 447, 843, 595, 53, 584, 809, 54, 850, 163,
    113, 763, 146, 373, 92, 891, 443, 1008, 172, 620, 719, 569, 134, 847, 195, 678,
};
#else
static bar_value values[ELEMENT_COUNT];
#endif
static unsigned int framebuffer[2][PIXEL_COUNT];

struct ColumnState {
    unsigned int height_quarters;
    unsigned int color;
};

/* Each buffer has its own history. Zero height represents an untouched column. */
static struct ColumnState rendered_columns[2][ELEMENT_COUNT];

/* Zero means the normal color. Nonzero entries hold its XOR delta. */
static unsigned int finalized_color[ELEMENT_COUNT];

/* ========================================================================= */
/* Array initialization                                                      */
/* ========================================================================= */

#if SCREEN_SETTING != 64u && SCREEN_SETTING != 255u && !defined(QUICKSORT_FIXED_SCREEN_SETTING)
static unsigned int rng_state = RANDOM_SEED;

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
        bar_value saved;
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
#endif

/* ========================================================================= */
/* Rendering                                                                 */
/* ========================================================================= */

/* These render paths have been measured on the fixed 16 and 32 examples. */
#if defined(QUICKSORT_FIXED_SCREEN_SETTING) && (SCREEN_SETTING == 16u || \
    (SCREEN_SETTING == 32u && !defined(QUICKSORT_FAST_ANIMATION)))
#define QUICKSORT_COMPACT_RENDERING
#endif

#if ANTIALIAS_TOP
/* Fractions are in quarters. Masks keep the packed RGB lanes independent. */
static unsigned int quarter_color(unsigned int color, unsigned int quarters)
{
    unsigned int quarter = (color >> 2) & 0x3F3F3F00u;
    unsigned int half;
    if (quarters == 1u)
        return quarter;

    unsigned int shifted = color >> 1;
    half = shifted & 0x7F7F7F00u;
    if (quarters == 2u)
        return half;

    /* floor(3*c/4) is floor(c/2) + floor(c/4) plus one for c mod 4 == 3. */
    return half + quarter + (color & shifted & 0x01010100u);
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
#if (ELEMENT_COUNT & (ELEMENT_COUNT - 1u)) == 0
    struct ColumnState *columns = rendered_columns[buffer];
#else
    struct ColumnState *columns = buffer ? rendered_columns[1] : rendered_columns[0];
#endif
    struct ColumnState *cached = &columns[x];
    unsigned int old_height = cached->height_quarters;

    if (old_height == height_quarters) {
        if (cached->color == color)
            return;
    }

    cached->height_quarters = height_quarters;
    cached->color = color;

#if ANTIALIAS_TOP
    unsigned int covered_rows = (height_quarters + 3u) >> 2;
    unsigned int old_covered_rows = (old_height + 3u) >> 2;
#else
    unsigned int covered_rows = height_quarters >> 2;
    unsigned int old_covered_rows = old_height >> 2;
#endif
#if COLOR_BACKGROUND != 0
    /* Untouched columns need a full background fill for nonblack backgrounds. */
    if (old_height == 0u)
        old_covered_rows = HEIGHT;
#endif

    /* Buffer is 0 or 1. Select the second frame offset without a multiply. */
    unsigned int frame_offset = (0u - buffer) & (HEIGHT * ROW_BYTES);
    unsigned int end = (unsigned int)framebuffer[0] + x * 4u
        + frame_offset + HEIGHT * ROW_BYTES;
    unsigned int top = end - ROW_OFFSET(covered_rows);

    /* Clear the rows exposed by a shrinking bar. */
    if (old_covered_rows > covered_rows) {
        unsigned int address = end - ROW_OFFSET(old_covered_rows);
        unsigned int clear_end = top - ROW_OFFSET((old_covered_rows - covered_rows) & 3u);
        if (address != clear_end) {
            do {
                STORE_FOUR_ROWS(address, COLOR_BACKGROUND);
            } while (address != clear_end);
        }
        if (address != top) {
            do {
                *(unsigned int *)address = COLOR_BACKGROUND;
                address += ROW_BYTES;
            } while (address != top);
        }
    }

#if ANTIALIAS_TOP
    unsigned int quarters = height_quarters & 3u;
    if (quarters != 0u) {
        *(unsigned int *)top = quarter_color(color, quarters);
        top += ROW_BYTES;
    }
#endif

    /* A group fits when its final row is strictly before end. */
    unsigned int bulk_limit = end - (SOLID_BLOCK_ROWS - 1u) * ROW_BYTES;
    if (top < bulk_limit) {
        do {
            STORE_FOUR_ROWS(top, color);
#if SOLID_BLOCK_ROWS > 4u
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
            STORE_FOUR_ROWS(top, color);
#endif
        } while (top < bulk_limit);
    }

#if SOLID_BLOCK_ROWS > 4u
    unsigned int group_limit = end - 3u * ROW_BYTES;
    if (top < group_limit) {
        do {
            STORE_FOUR_ROWS(top, color);
        } while (top < group_limit);
    }
#endif
#ifdef QUICKSORT_COMPACT_RENDERING
    /* The main loop leaves at most three rows. Write the tail without a loop. */
    if (end - top >= 2u * ROW_BYTES) {
        *(unsigned int *)top = color;
        top += ROW_BYTES;
        *(unsigned int *)top = color;
        top += ROW_BYTES;
    }
    if (top != end)
        *(unsigned int *)top = color;
#else
    if (top != end) {
        do {
            *(unsigned int *)top = color;
            top += ROW_BYTES;
        } while (top != end);
    }
#endif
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

static unsigned int base_color(unsigned int index)
{
#if defined(QUICKSORT_COMPACT_RENDERING) && COLOR_NORMAL == 0xFFFFFFFFu
    return ~finalized_color[index];
#else
    return finalized_color[index] ^ COLOR_NORMAL;
#endif
}

static void mark_finalized(unsigned int index)
{
    if (finalized_color[index] != 0u)
        return;

    finalized_color[index] = COLOR_FINALIZED ^ COLOR_NORMAL;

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

#ifdef QUICKSORT_COMPACT_RENDERING
/* A terminator lets the restore loop carry just a cursor across draws. */
#define HIGHLIGHT_END (NO_INDEX + 1u)
static unsigned int previous_highlight[2][4];
#else
static unsigned int previous_highlight[2][3];
#endif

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

#ifdef QUICKSORT_FAST_ANIMATION
/* A completed swap updates the presented buffer first. Repair the same
 * columns in the other buffer before its next presentation. */
static unsigned int pending_swap[2] = { NO_INDEX, NO_INDEX };
#endif

enum HighlightStyle {
    SCAN_HIGHLIGHTS,
    SWAP_HIGHLIGHTS,
    FINAL_HIGHLIGHTS
};

static const unsigned int highlight_colors[][2] = {
    { COLOR_SCAN, COLOR_BOUNDARY },
    { COLOR_SWAP, COLOR_SWAP },
    { COLOR_PIVOT, COLOR_SWAP }
};

static void visualize(
    unsigned int h0,
    unsigned int h1,
    unsigned int h2,
    enum HighlightStyle style
)
{
#ifdef QUICKSORT_COMPACT_RENDERING
    const unsigned int *colors = highlight_colors[style];
#endif
    unsigned int buffer = back_buffer;
    unsigned int *previous = previous_highlight[0];

    if (buffer != 0u) {
        previous = previous_highlight[1];
    }

#ifdef QUICKSORT_FAST_ANIMATION
    restore_if_visible(buffer, pending_swap[0], h0, h1, h2);
    restore_if_visible(buffer, pending_swap[1], h0, h1, h2);
    if (style != SCAN_HIGHLIGHTS && h1 != NO_INDEX) {
        pending_swap[0] = h0;
        pending_swap[1] = h1;
    } else {
        pending_swap[0] = NO_INDEX;
        pending_swap[1] = NO_INDEX;
    }
#endif

    /* Swapped columns already receive their new bars through the highlights. */
#ifdef QUICKSORT_COMPACT_RENDERING
    for (;;) {
        unsigned int index = *previous;
        if (index == HIGHLIGHT_END)
            break;
        restore_if_visible(back_buffer, index, h0, h1, h2);
        ++previous;
    }
    previous -= 3u;

    /* Reload the buffer for each draw so it needn't live across calls. */
    if (h0 != NO_INDEX && h0 != h1 && h0 != h2)
        draw_column(back_buffer, h0, colors[0]);
    if (h1 != NO_INDEX && h1 != h2)
        draw_column(back_buffer, h1, colors[1]);
    if (h2 != NO_INDEX)
        draw_column(back_buffer, h2, COLOR_PIVOT);
    buffer = back_buffer;
#else
    for (const unsigned int *old = previous; old != previous + 3u; old += 1u)
        restore_if_visible(buffer, *old, h0, h1, h2);

    /* Later highlights have priority when indices overlap. */
    if (h0 != NO_INDEX && h0 != h1 && h0 != h2)
        draw_column(buffer, h0, highlight_colors[style][0]);
    if (h1 != NO_INDEX && h1 != h2)
        draw_column(buffer, h1, highlight_colors[style][1]);
    if (h2 != NO_INDEX)
        draw_column(buffer, h2, COLOR_PIVOT);
#endif

    /*
     * Remember what this particular framebuffer now contains.
     */

    previous[0] = h0;
    previous[1] = h1;
    previous[2] = h2;

    /*
     * Present completed buffer.
     */

    unsigned int *pixels = buffer ? framebuffer[1] : framebuffer[0];
    screen(
        1u,
        (unsigned int)
        pixels
    );

    /*
     * Swap buffers.
     */

    back_buffer = buffer ^ 1u;
}

/* ========================================================================= */
/* Quicksort partition                                                       */
/* ========================================================================= */

static unsigned int partition(
    unsigned int low,
    unsigned int high
)
{
    bar_value pivot;
    unsigned int i;
    unsigned int j;
    bar_value tmp;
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

#ifdef QUICKSORT_FAST_ANIMATION
        /* Sample scans. Completed swaps are still shown individually. */
        if (((j - low) & 7u) == 0u)
#endif
            visualize(j, i, high, SCAN_HIGHLIGHTS);
        if (values[j] < pivot) {
            if (i != j) {

                /*
                 * Show impending swap.
                 */

#ifndef QUICKSORT_FAST_ANIMATION
                visualize(i, j, high, SWAP_HIGHLIGHTS);
#endif
                tmp =
                    values[i];
                values[i] =
                    values[j];
                values[j] =
                    tmp;

                /*
                 * Show result of swap.
                 */

                visualize(i, j, high, SWAP_HIGHLIGHTS);
            }

            i += 1u;
        }

        j += 1u;
    }

    /*
     * Put pivot in its final position.
     */

    if (i != high) {
#ifndef QUICKSORT_FAST_ANIMATION
        visualize(i, high, NO_INDEX, SWAP_HIGHLIGHTS);
#endif
        tmp =
            values[i];
        values[i] =
            values[high];
        values[high] =
            tmp;
        visualize(i, high, NO_INDEX, FINAL_HIGHLIGHTS);
    }
    else {
        visualize(high, NO_INDEX, NO_INDEX, FINAL_HIGHLIGHTS);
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

    /*
     * Display the zeroed buffer while preparing the first image.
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

#if SCREEN_SETTING != 64u && SCREEN_SETTING != 255u && !defined(QUICKSORT_FIXED_SCREEN_SETTING)
    initialize_values();
    shuffle_values();
#endif

#if (ROW_BYTES & (ROW_BYTES - 1u)) != 0
    unsigned int offset = 0u;
    for (unsigned int row = 0u; row <= HEIGHT; row += 1u) {
        row_offsets[row] = offset;
        offset += ROW_BYTES;
    }
#endif

    /*
     * Neither buffer initially contains highlights.
     */

#ifdef QUICKSORT_COMPACT_RENDERING
    previous_highlight[0][3] = previous_highlight[1][3] = HIGHLIGHT_END;
#endif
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

    /* Present the first image before preparing the other buffer. */
    draw_all(1u);
    screen(1u, (unsigned int)framebuffer[1]);
    draw_all(0u);
    back_buffer = 0u;
    quicksort();

    /*
     * Every position is yellow once quicksort knows it is final.
     * Transition the completed array to green.
     */
    completion_green();
    return 0;
}
