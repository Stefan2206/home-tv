                raise ValueError("Only favorites validation is supported")
            if options.get("engine", "ffmpeg").lower() != "ffmpeg" or not shutil.which("ffmpeg"):
                raise RuntimeError("FFmpeg is required for stream validation")

        if source_files and len(source_files) != len(sources):
            raise ValueError("The number of --source-file values must match config sources")
        for index, url in enumerate(sources):
            try:
                text = (source_files[index].read_text(encoding="utf-8-sig") if source_files else
                        fetch(url, config["request_timeout_seconds"], config["user_agent"]))
                channels, source_epg = parse_m3u(text, index)
                if not channels:
                    raise ValueError("Source contained no HTTP(S) entries")
            except Exception as exc:
                source_reports.append({"url": url, "status": "failed", "error": str(exc)})
                raise
            all_channels.extend(channels)
            epg_urls.extend(source_epg)
            source_reports.append({"url": url, "entries": len(channels), "status": "ok"})

        # Full catalog: every source and language, not just favorites.
        catalog, removed = deduplicate(all_channels)
        if len(catalog) < int(config["minimum_channels"]):
            raise ValueError(f"Safety check failed: only {len(catalog)} channels")

        def check(favorite: dict):
            candidates = candidates_for(favorite, all_channels, sources, options)
            return pick_favorite(
                favorite, candidates, options, prior.get(favorite["name"], {}), validate
            )

        workers = max(1, min(12, int(options.get("parallel_workers", 6))))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(check, config["favorites"]))

        details = [detail for _, detail in results]
        selections = [(detail["name"], channel)
                      for channel, detail in results if channel is not None]
        found = [name for name, _ in selections]
        missing = [detail["name"] for detail in details if detail["name"] not in found]
        # Update A-Z with validated choices without losing other channels.
        catalog = apply_favorite_selections(catalog, selections)
        if len(catalog) < int(config["minimum_channels"]):
            raise ValueError("Safety check failed after applying favorites")
        playlist = render_selected(catalog, epg_urls, selections)
        reparsed, _ = parse_m3u(playlist)
        expected_entries = len(catalog) + len(found)
        if len(reparsed) != expected_entries:
            raise ValueError(f"Output validation failed: {len(reparsed)} of {expected_entries} entries")
        counts: dict[str, int] = {}
        for channel in catalog:
            counts[quality(channel)] = counts.get(quality(channel), 0) + 1

        report = {
            "status": "ok", "started_at": started, "finished_at": utc_now(),
            "sources": source_reports, "source_entries": len(all_channels),
            "catalog_channels": len(catalog), "output_entries": expected_entries,
            "duplicate_candidates_removed": removed, "resolution_counts": counts,
            "favorites_found": found, "favorites_missing": missing,
            "favorites_working": [d["name"] for d in details if d["status"] == "working"],
            "favorites_unavailable": [d["name"] for d in details
                if d["status"] in {"not_found", "unavailable", "last_known_good_unverified"}],
            "favorites_not_checked": [d["name"] for d in details if d["status"] == "not_checked"],
            "favorite_details": details,
            "stream_validation_enabled": validate,
            "last_good_output_retained": False,
            "note": ("Video samples are checked from the runner only. A-Z is untested. "
                     "Language is based on source classification, not speech analysis. "
                     "Playback in Dubai and licensing are not guaranteed.")
        }
        atomic_text(output_path, playlist)
        atomic_text(status_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        return 0
    except Exception as exc:
        report = {
            "status": "failed", "started_at": started, "finished_at": utc_now(),
            "sources": source_reports, "error": f"{type(exc).__name__}: {exc}",
            "last_good_output_retained": output_path.exists(),
            "favorite_details": list(prior.values())
        }
        atomic_text(status_path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(report["error"], file=sys.stderr)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=ROOT / "config.json")
    parser.add_argument("--output", type=Path, default=ROOT / "home-tv.m3u")
    parser.add_argument("--status", type=Path, default=ROOT / "status.json")
    parser.add_argument("--source-file", type=Path, action="append", default=[])
    parser.add_argument("--validate-local-sources", action="store_true",
                        help="Also probe URLs when using local playlist fixtures")
    args = parser.parse_args()
    return build(args.config, args.output, args.status, args.source_file or None, args.validate_local_sources)


if __name__ == "__main__":
    raise SystemExit(main())

