# Image quality

How the AVIF setting (quality 60, 4:2:0) was chosen. Measured 2026-12-07 and 2026-12-23; changed from quality 55, 4:4:4 on 2026-12-23.

## Method

- 99 `.webp` files, sampled at random across the folders of a test set.
- Each encoded at quality 55, 65 and 75, with 4:2:0 and 4:4:4 colour. Quality 60 and the comparison under Choice were added on 2026-12-23 with the same images and scorer; the 55 results came out the same.
- Scored against the `.webp` with SSIMULACRA2 (whole image and 256 px tiles) and Butteraugli, from `libjxl` 0.13.0.

The score measures loss **added** to the `.webp`, not distance from the artist's original.

## Results

| Quality, colour | Size vs `.webp` | Median score | Lowest image | Lowest tile | Larger than `.webp` |
|---|---|---|---|---|---|
| 55, 4:2:0 | 43% | 79.9 | 72.9 | 58.3 | 0 |
| 55, 4:4:4 | 45% | 80.9 | 74.4 | 63.4 | 0 |
| **60, 4:2:0** | **51%** | **81.8** | **76.3** | **61.2** | **0** |
| 65, 4:2:0 | 56% | 82.8 | 77.9 | 62.7 | 0 |
| 65, 4:4:4 | 59% | 83.6 | 79.1 | 68.4 | 0 |
| 75, 4:2:0 | 77% | 85.1 | 82.2 | 68.0 | 35 |
| 75, 4:4:4 | 80% | 85.5 | 82.5 | 75.1 | 37 |

As a rough SSIMULACRA2 guide, 90 is visually lossless, 80 very high and 70 high.

## Choice

4:2:0, because 4:4:4 does not open on Android. One comic page was tried in KMReader on an Android phone:

| Encoding | Result |
|---|---|
| 4:4:4 AVIF, original and re-encoded | Fails |
| 4:2:0 AVIF, quality 55, 8-bit | Loads |
| JPEG | Loads |

4:4:4 needs AV1 High profile; 4:2:0 at 8-bit is Main profile.

The first choice was 55 with 4:4:4, the smallest setting with a median of at least 80 and no whole image below 70 (three of the 99 images had a tile below 70). At the same quality, 4:2:0 lowers the median by 1.0 to 79.9, just under that target, so the quality was raised to make up for it:

| 4:2:0 at quality | Size vs `.webp` | Median score | Images scoring at least as well as 55, 4:4:4 |
|---|---|---|---|
| 55 | 43.1% | 79.9 | 2 of 99 |
| 57 | 44.9% | 80.4 | 10 of 99 |
| 58 | 46.4% | 80.8 | 36 of 99 |
| 59 | 48.5% | 81.4 | 98 of 99 |
| **60** | **50.6%** | **81.8** | **98 of 99** |

58 matches the old setting on the median; 60 beats it on nearly every image. Thin coloured lines are still softer: the lowest tile is 61.2 against 63.4, and 4:2:0 only passes that at about 68 (65% of the size). Three images have a tile below 70, as before.

It is **not visually lossless**: with 4:4:4 the median Butteraugli maximum was already about 3.4, where about 1 or below is indistinguishable. No side-by-side review by eye has been recorded. For higher quality, 65 with 4:2:0 costs about 56% of the original size.

The test script is not part of this repository.
