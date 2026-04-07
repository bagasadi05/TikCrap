import argparse
import os
import sys
import atexit
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt, IntPrompt
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn, TimeElapsedColumn
from rich.text import Text

from tiktok_searcher import search_tiktok
from snaptik_downloader import download_tiktok_video, inspect_tiktok_candidate, move_file_to_quarantine

console = Console()

# Suppress annoying undetected_chromedriver exit errors
def suppress_uc_errors():
    devnull = open(os.devnull, 'w')
    sys.stderr = devnull
atexit.register(suppress_uc_errors)

def print_banner():
    banner_text = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
                 TIKCRAP
          [ TikTok Downloader Edition ]
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    """
    console.print(Panel(Text(banner_text, style="bold cyan", justify="center"), border_style="blue", expand=False))

def main():
    parser = argparse.ArgumentParser(description="TikTok Video Searcher and Downloader")
    parser.add_argument("keyword", type=str, nargs='?', default=None, help="Keyword to search on TikTok")
    parser.add_argument("--count", type=int, default=0, help="Number of videos to download")
    parser.add_argument("--visible", action="store_true", help="Show browser window instead of running headless")
    parser.add_argument("--quality", choices=["h264", "hd"], default="h264", help="Preferred output quality")
    args = parser.parse_args()
    
    keyword = args.keyword
    count = args.count
    headless_mode = not args.visible
    prefer_hd = args.quality == "hd"

    os.system('cls' if os.name == 'nt' else 'clear')
    print_banner()

    if not keyword:
        keyword = Prompt.ask("\n[bold yellow]?[/bold yellow] Masukkan keyword video (contoh: [cyan]baju kemeja pria[/cyan])").strip()
        while not keyword:
            console.print("[bold red]! Keyword tidak boleh kosong.[/bold red]")
            keyword = Prompt.ask("[bold yellow]?[/bold yellow] Masukkan keyword video").strip()
            
    if count <= 0:
        count = IntPrompt.ask("[bold yellow]?[/bold yellow] Berapa banyak video yang ingin didownload?", default=5)

    console.print(
        f"\n[bold green][*][/bold green] Memulai pencarian TikTok untuk: "
        f"[bold magenta]'{keyword}'[/bold magenta] (target: {count} video | "
        f"quality: {args.quality.upper()} | headless: {'ON' if headless_mode else 'OFF'})"
    )
    
    # 1. Search TikTok and get URLs
    with Progress(SpinnerColumn("dots", style="cyan"), TextColumn("[progress.description]{task.description}"), transient=True) as progress:
        progress.add_task(description="[cyan]Sedang mencari video... Mohon tunggu...[/cyan]", total=None)
        search_result = search_tiktok(
            keyword,
            count,
            headless=headless_mode,
            return_info=True,
            fetch_limit=max(24, count * 8),
        )
        video_urls = search_result.urls
    
    if not video_urls:
        reason = search_result.error or "Tidak ada video yang ditemukan. Mungkin diblokir oleh TikTok."
        console.print(f"\n[bold red][-] {reason}[/bold red]")
        Prompt.ask("\nTekan Enter untuk keluar")
        return

    clean_candidates = []
    skipped_candidates = 0
    with Progress(SpinnerColumn("dots", style="cyan"), TextColumn("[progress.description]{task.description}"), transient=True) as progress:
        progress.add_task(description="[cyan]Memeriksa kandidat dan memfilter watermark...[/cyan]", total=None)
        for url in video_urls:
            inspection = inspect_tiktok_candidate(url, prefer_hd=prefer_hd)
            if inspection.success and inspection.eligible and inspection.clean_available:
                clean_candidates.append(inspection)
            else:
                skipped_candidates += 1

    clean_candidates.sort(key=lambda item: item.score, reverse=True)
    selected_candidates = clean_candidates[:count]

    if not selected_candidates:
        console.print("\n[bold red][-] Semua kandidat terfilter. Tidak ada video clean-ready yang lolos watermark preflight.[/bold red]")
        Prompt.ask("\nTekan Enter untuk keluar")
        return

    console.print(
        f"[bold green][+][/bold green] Kandidat terkumpul: [bold yellow]{len(video_urls)}[/bold yellow] | "
        f"clean-ready: [bold cyan]{len(clean_candidates)}[/bold cyan] | "
        f"terfilter: [bold red]{skipped_candidates}[/bold red]"
    )
    if len(selected_candidates) < count:
        console.print(
            f"[bold yellow][!][/bold yellow] Hanya [bold yellow]{len(selected_candidates)}[/bold yellow] video clean-ready yang tersedia "
            f"dari target [bold yellow]{count}[/bold yellow]."
        )
    
    # 2. Download each video via snaptik
    os.makedirs("downloads", exist_ok=True)
    
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        console=console
    ) as progress:
        download_task = progress.add_task("[bold blue]Proses Pengunduhan...[/bold blue]", total=len(selected_candidates))
        
        for i, candidate in enumerate(selected_candidates):
            progress.update(download_task, description=f"[bold blue]Mengunduh Video {i+1}/{len(selected_candidates)}...[/bold blue]")
            
            result = download_tiktok_video(
                candidate.url,
                output_dir="downloads",
                prefer_hd=prefer_hd,
                return_info=True,
                prefetched_video_data=candidate.video_data,
                reuse_existing_file=False,
            )
            if result.success:
                risk_status = str(getattr(result, "watermark_status", "unknown") or "unknown").strip().lower()
                risk_confidence = float(getattr(result, "watermark_confidence", 0.0) or 0.0)
                if risk_status == "suspected" or (risk_status == "unknown" and risk_confidence >= 0.55):
                    quarantine_path = move_file_to_quarantine(result.filename, quarantine_root=os.path.join("downloads", "_quarantine"), reason_slug="cli-filter")
                    if quarantine_path:
                        console.print(
                            f"  [bold yellow]⚠[/bold yellow] [dim]Video berisiko watermark "
                            f"({int(risk_confidence * 100)}%): {result.watermark_detail}. Dipindahkan ke {quarantine_path}.[/dim]"
                        )
                    else:
                        console.print(
                            f"  [bold yellow]⚠[/bold yellow] [dim]Video berisiko watermark "
                            f"({int(risk_confidence * 100)}%): {result.watermark_detail}. Gagal dipindah ke karantina.[/dim]"
                        )
                else:
                    console.print(f"  [bold green]✓[/bold green] [dim]{result.message}[/dim]")
            else:
                console.print(f"  [bold red]✗[/bold red] [dim]{result.message or f'Gagal mendownload video {i+1}'}[/dim]")
                
            progress.advance(download_task)

    console.print(f"\n[bold green]✨ Selesai![/bold green] Semua video clean-ready yang lolos filter telah diproses dan disimpan di folder [bold yellow]downloads/[/bold yellow].")
    Prompt.ask("\nTekan Enter untuk menutup program")

if __name__ == "__main__":
    main()
