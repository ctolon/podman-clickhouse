# Compression

How tables are compressed on disk, what to set and how to measure it. Tested on 26.8.73.10, the version of this cluster.

## In short
1. **Fix the table first.** The right types and sorting key save more than any codec.
2. **Set `ZSTD(1)` for large tables.** Without it this version uses `LZ4`.
3. **Add `DoubleDelta` or `Delta` to columns that grow steadily**, such as times and running numbers.
4. **Measure, then decide.** A codec that fits badly makes a column larger.

> The [ClickHouse guide](https://clickhouse.com/docs/guides/clickhouse/data-modelling/compression/compression-in-clickhouse) says "leave the codec unset" for version **26.12 and later**. There, large parts get `ZSTD(3)` and suitable codecs are chosen automatically. In 26.8 this is not so: every part gets `LZ4`, and the automatic choice is off. Read this page again when you upgrade.

## What applies now
| Setting | Value here | Meaning |
|---|---|---|
| Codec of a table without a setting | `LZ4` | For small and large parts |
| `default_compression_codec` | empty | Codec for all columns of a table that have no own `CODEC` |
| `enable_adaptive_codec_selection` | 0 | 1: merges try `T64` and no compression per block, and keep the smallest. Integers, dates and decimals only |
| `marks_compression_codec`, `primary_key_compression_codec` | `ZSTD(3)` | Index files. Leave |
| `network_compression_method` | `LZ4` | Between nodes and native clients. Leave: the network is private and fast |
| `temporary_files_codec` | `LZ4` | Sorting on disk. Leave |

ClickHouse looks for a codec in this order: the column, the table setting (or its server default in `<merge_tree>`), then `<compression>`.

## Types and sorting key first
| Instead of | Use | Why |
|---|---|---|
| `String` with fewer than about 10,000 values | `LowCardinality(String)` | Stores each text once |
| `DateTime64` without need for milliseconds | `DateTime` | Half the size |
| `Int64` for small numbers | `UInt8`, `UInt16`, `UInt32` | Smaller also in memory |
| `Nullable(...)` without need | A default value | Saves one extra column |
| `String` for numbers, UUIDs, addresses | `UInt64`, `UUID`, `IPv4` | Compact and faster |

Sort by columns with few values first, then by time: `ORDER BY (kind, ts)`. Equal values then lie next to each other. The sorting key cannot be changed later, so decide it before you load data.

## Which codec
Always end with a general codec. `Default` stands for the codec of the table.

| Data | Codec | Note |
|---|---|---|
| Anything, text above all | `ZSTD(1)` | Higher levels cost much CPU and save little |
| Very often read, CPU is the limit | `LZ4` | Fastest to read, largest |
| Times and numbers with an even step | `CODEC(DoubleDelta, Default)` | Best with one row per interval |
| Numbers that grow in small steps | `CODEC(Delta, Default)` | Compare with `DoubleDelta` |
| Integers, dates, decimals in a small range | `CODEC(T64, Default)` | Not for random numbers |
| Measured values (`Float`) that change slowly | `CODEC(Gorilla, Default)` | Only `Float` types |
| Random values, hashes, UUIDs | none | Nothing helps |

Do not use the experimental codecs (`ALP`, `SZ3`, `Quantized`, `ZXC`) in production. `SZ3` also changes your values.

## Set it
**New table:**
```sql
CREATE TABLE app.events
(
    ts      DateTime CODEC(DoubleDelta, Default),
    kind    LowCardinality(String),
    user_id UInt64,
    amount  Decimal(12, 2) CODEC(T64, Default),
    payload String
)
ENGINE = ReplicatedMergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (kind, ts)
SETTINGS default_compression_codec = 'ZSTD(1)';
```

**Existing table:**
```sql
ALTER TABLE app.events MODIFY SETTING default_compression_codec = 'ZSTD(1)';
ALTER TABLE app.events MODIFY COLUMN ts CODEC(DoubleDelta, Default);
ALTER TABLE app.events MODIFY COLUMN ts REMOVE CODEC;      -- undo
```
This is quick and changes **new** parts only. Old parts change when they are merged. A change in `app` reaches all replicas by itself.

**Old data now.** This rewrites the partition, so it needs free disk space and I/O. Do it for one partition at a time, in a quiet hour:
```sql
OPTIMIZE TABLE app.events PARTITION ID '202601' FINAL;
```

**Stronger compression for old data only.** Useful for data that is kept for years and rarely read:
```sql
ALTER TABLE app.events MODIFY TTL
    ts + INTERVAL 30 DAY RECOMPRESS CODEC(ZSTD(6)),
    ts + INTERVAL 400 DAY;
```
`MODIFY TTL` replaces the whole TTL. Repeat the rule that deletes old rows, otherwise they are kept forever. It also starts to rewrite the existing parts that are old enough.

**For the whole server:** see [the next section](#one-setting-for-the-whole-server).

**Automatic choice (optional).** `enable_adaptive_codec_selection = 1` per table is a cheap way to get `T64` where it helps. It works at the next merge, not at the INSERT. Columns with their own `CODEC` are left out.

Never change the tables in the database `langfuse`. Langfuse owns them.

## One setting for the whole server
This repository sets nothing, so everything is `LZ4`. To change that, create `clickhouse/config.d/55-compression.xml` with **one** of these profiles.

| Profile | For whom | Effect |
|---|---|---|
| A. No file | CPU is the limit, or the disk is less than half full | `LZ4`, the least CPU |
| **B. Large parts only** | **The best start when you need disk space** | INSERTs stay cheap. Only merged parts from 100 MiB use `ZSTD(1)` |
| C. All parts | Disk is the limit and CPU is free | Smaller also in the first minutes. More CPU for every INSERT |
| D. B, and old data stronger | Data is kept for years and rarely read | B, plus `RECOMPRESS` in the TTL of single tables, see above |

Profile B:
```xml
<clickhouse>
    <compression>
        <case>
            <min_part_size>104857600</min_part_size>
            <min_part_size_ratio>0</min_part_size_ratio>
            <method>zstd</method>
            <level>1</level>
        </case>
    </compression>
</clickhouse>
```
Profile C:
```xml
<clickhouse>
    <merge_tree>
        <default_compression_codec>ZSTD(1)</default_compression_codec>
    </merge_tree>
</clickhouse>
```
In both cases a codec of a column or table still wins. The system log tables are included.

| Machine | Suggestion |
|---|---|
| Up to 8 vCPU (this cluster has 4) | A. Use `ZSTD(1)` only for the one or two largest tables |
| 16 vCPU, 64 GB, 500 GB | A until the disk is half full, then B |
| 32 vCPU or more | B |
| Slow or small disk, few INSERTs | C |

This table is a judgement from the measurements below, not a test of each machine size.

**Deploy it**
1. Put the same file on every node. Deploy one node at a time, as for every change. It needs a restart.
2. Until all nodes have it, large merges are done twice: a replica whose result is not equal to the others throws its own away and downloads the part. We saw this as error 40 (`CHECKSUM_DOESNT_MATCH`) in `system.part_log`. No data is lost, but do not stay in this state.
3. Old parts change only when they are merged. Large old parts may never merge again: use `OPTIMIZE ... PARTITION` for them, except in `langfuse`.
4. Watch CPU and running merges for a day.

To go back, delete the file and deploy again. Parts with `ZSTD` stay readable.

### Effect on Langfuse
The setting changes how Langfuse data is stored, but not the tables. No `ALTER` is needed, and Langfuse upgrades are not affected.

Langfuse sets `ZSTD(3)` itself for `input` and `output` in `events_full`. **Prompts and responses are already compressed well, and this setting does not change them.** Everything else follows the server: IDs, metadata, tools, cost and all of `events_core`, including its short previews of prompts.

We created both tables from the Langfuse migrations, with 150,000 generated events (sizes in MiB):

| | `LZ4` | `ZSTD(1)` | `ZSTD(3)` |
|---|---|---|---|
| `events_core`, on disk | 51.0 | 32.4 (-36%) | 31.3 |
| `events_full`, on disk | 96.5 | 82.9 (-14%) | 82.6 |
| ... `input` and `output` | 16.7 | 16.7 | 16.7 |
| ... other columns | 30.8 | 17.4 (-44%) | 17.0 |
| ... search indexes | 48.8 | 48.8 | 48.8 |
| INSERT into `events_full`, CPU | 5.2 s | 5.1 s | 4.5 s |
| Dashboard query on `events_core`, CPU | 4 ms | 5 ms | 4 ms |
| Read all fields of one project, CPU | 21 ms | 26 ms | 23 ms |

- INSERTs did not become slower. Building the search indexes costs far more than the codec.
- Reading needs a little more CPU. Nobody will notice it in the user interface.
- **Expect less than this with real data.** Our prompts were made from repeated text and compress too well. Long, varied prompts take a larger share, and that share does not change.
- For Langfuse the retention time saves much more than any codec. See [LANGFUSE.md](LANGFUSE.md#retention-and-disk).

**Result:** profile B is safe for Langfuse and saves mainly in `events_core`. Do it for the disk space, not for speed.

## Measure
Which columns use the disk:
```sql
SELECT name, type, compression_codec,
       formatReadableSize(data_compressed_bytes) AS compressed,
       formatReadableSize(data_uncompressed_bytes) AS uncompressed,
       round(data_uncompressed_bytes / nullIf(data_compressed_bytes, 0), 1) AS ratio
FROM system.columns
WHERE database = 'app' AND table = 'events'
ORDER BY data_compressed_bytes DESC;
```
Which codec the parts have:
```sql
SELECT default_compression_codec, part_type, count() AS parts, formatReadableSize(sum(bytes_on_disk)) AS size
FROM system.parts WHERE active AND database = 'app' AND table = 'events'
GROUP BY ALL;
```
What the automatic choice took: `SELECT * FROM mergeTreeCodecBlockCounts('app', 'events');`

All columns show 0 bytes? The parts are small and have the type `Compact`, where ClickHouse does not count per column. Test with more data, or create the test table with `min_bytes_for_wide_part = 0`.

**Compare safely:** create a copy with other codecs, load one typical partition, compare, drop the copy.
```sql
CREATE TABLE app.events_test AS app.events
ENGINE = ReplicatedMergeTree PARTITION BY toYYYYMM(ts) ORDER BY (kind, ts)
SETTINGS default_compression_codec = 'ZSTD(1)', min_bytes_for_wide_part = 0;
INSERT INTO app.events_test SELECT * FROM app.events WHERE toYYYYMM(ts) = 202601;
OPTIMIZE TABLE app.events_test FINAL;
```

## Our measurement
6 million generated rows, 625 MiB uncompressed. One node, one run. Use it for the direction, not as a promise for your data.

| Table | Size | INSERT, CPU | Read, CPU |
|---|---|---|---|
| `LZ4` (nothing set) | 324 MiB | 1.4 s | 71 ms |
| `ZSTD(1)` | 190 MiB | 1.9 s | 163 ms |
| `ZSTD(1)` and automatic choice | 183 MiB | 1.8 s | not measured |
| `ZSTD(3)` | 193 MiB | 2.2 s | 128 ms |
| `ZSTD(9)` | 187 MiB | 7.7 s | 122 ms |
| `ZSTD(1)` and a fitting codec per column | **159 MiB** | 1.7 s | 122 ms |

Single columns in MiB, always with `ZSTD(1)`:

| Column | No extra codec | `Delta` | Best |
|---|---|---|---|
| Running number | 5.85 | 2.22 | 0.05 `DoubleDelta` |
| Time, every 5 seconds | 16.32 | 0.03 | 0.03 `DoubleDelta` |
| Price, random | 16.34 | 16.65, **larger** | 12.21 `T64` |
| Views, many small and few large | 9.68 | 13.42, **larger** | 8.78 `T64` |
| Temperature | 42.4 | 39.26 | 38.5 `Gorilla` |

What it shows:
- `ZSTD(1)` saved 41% against `LZ4`, for about a third more CPU at INSERT and about twice the CPU when reading.
- `ZSTD(9)` needed four times the CPU of `ZSTD(1)` at INSERT and saved 2% more.
- `ZSTD(3)` was not better than `ZSTD(1)` here.
- `Delta` made two of five columns larger.

The read times are small, so the differences between the `ZSTD` levels are noise.

## Problems
| Message or symptom | Reason |
|---|---|
| `does not compress anything` | A general codec is missing at the end: `CODEC(Delta, Default)` |
| `does not make sense to apply any transformations after generic compression` | Wrong order. `ZSTD` or `LZ4` comes last |
| `floating-point time series codec to non-floating-point columns` | `Gorilla` works only with `Float` |
| `not applicable for String` | `Delta` and similar codecs need numbers or dates |
| Size did not change after `ALTER` | Only new and merged parts use the new codec |
| INSERTs or merges became slow | The level is too high. Go back to `ZSTD(1)` |

Do not switch these checks off with `allow_suspicious_codecs`.

See also: [SIZING.md](SIZING.md) for the disk size, [CONFIG_REFERENCE.md](CONFIG_REFERENCE.md) for all server settings.
