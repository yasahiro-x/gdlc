# Image quality

How the AVIF setting (quality 55, 4:4:4) was chosen, tested 2026-12-07.

## Method

- 99 `.webp` files, sampled at random across the folders of a test set.
- Each encoded at quality 55, 65 and 75, with 4:2:0 and 4:4:4 colour.
- Scored against the `.webp` with SSIMULACRA2 (whole image and 256 px tiles) and Butteraugli, from `libjxl` 0.13.0.

The score measures loss **added** to the `.webp`, not distance from the artist's original.

## Results

| Quality, colour | Size vs `.webp` | Median score | Lowest image | Lowest tile | Larger than `.webp` |
|---|---|---|---|---|---|
| 55, 4:2:0 | 43% | 79.9 | 72.9 | 58.3 | 0 |
| **55, 4:4:4** | **45%** | **80.9** | **74.4** | **63.4** | **0** |
| 65, 4:2:0 | 56% | 82.8 | 77.9 | 62.7 | 0 |
| 65, 4:4:4 | 59% | 83.6 | 79.1 | 68.4 | 0 |
| 75, 4:2:0 | 77% | 85.1 | 82.2 | 68.0 | 35 |
| 75, 4:4:4 | 80% | 85.5 | 82.5 | 75.1 | 37 |

As a rough SSIMULACRA2 guide, 90 is visually lossless, 80 very high and 70 high.

## Choice

55 with 4:4:4 was the smallest setting with a median of at least 80 and no whole image below 70. Three of the 99 images had a tile below 70.

It is **not visually lossless**: the median Butteraugli maximum was about 3.4, where about 1 or below is indistinguishable. No side-by-side review by eye has been recorded. For higher quality, 65 with 4:4:4 costs about 59% of the original size.

The test script is not part of this repository.
