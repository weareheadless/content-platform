#!/bin/bash

# ================= CONFIGURATION =================
VIDEO_ROOT="/var/www/reai_videos"
BACKUP_ROOT="/var/www/reai_videos/_backups"
LOG_FILE="/var/log/video_optimizer.log"
# =================================================

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" | tee -a "$LOG_FILE"
}

# Create backup directory if not exists
mkdir -p "$BACKUP_ROOT"

# Find all potential video files
find "$VIDEO_ROOT" -type f \( -name "*.mp4" -o -name "*.mov" -o -not -name "*.*" \) \
    -not -path "*/_backups/*" \
    -not -name ".*" | while read file; do

    # 1. SKIP CHECK: File modified in last 2 mins? (Upload in progress)
    if [ $(find "$file" -mmin -2) ]; then
        continue
    fi

    # 2. LOGIC: Define paths
    dir=$(dirname "$file")
    filename=$(basename "$file")
    rel_path="${dir#$VIDEO_ROOT}"
    backup_dir="$BACKUP_ROOT$rel_path"
    marker_file="$dir/.$filename.optimized"

    # 3. STATUS CHECK: Already optimized?
    if [ -f "$marker_file" ]; then
        if [ "$file" -ot "$marker_file" ]; then
            continue
        fi
        log "DETECTED UPDATE: $file is newer than its marker. Re-optimizing."
    fi

    log "STARTING PROCESSING: $file"

    # 4. BACKUP
    mkdir -p "$backup_dir"
    timestamp=$(date +%s)
    backup_file="$backup_dir/${filename}_backup_$timestamp"
    
    cp "$file" "$backup_file"
    if [ $? -ne 0 ]; then
        log "ERROR: Could not create backup. Skipping $file"
        continue
    fi

    # 5. OPTIMIZE
    temp_file="${file}.temp_opt.mp4"

    # FIX APPLIED HERE: -nostdin added
    ffmpeg -nostdin -y -v error -i "$file" \
        -c:v libx264 -crf 24 -preset fast \
        -c:a aac -b:a 128k \
        -movflags +faststart \
        -vf "scale='min(1920,iw)':-2" \
        "$temp_file"

    # 6. VERIFY & REPLACE
    if [ $? -eq 0 ]; then
        if [ -s "$temp_file" ]; then
            mv "$temp_file" "$file"
            touch "$marker_file"
            
            # Fix permissions
            chown www-data:www-data "$file"
            chown www-data:www-data "$marker_file"
            
            log "SUCCESS: Optimized $file. Original backed up to $backup_file"
        else
            log "ERROR: FFMPEG output empty. Keeping original."
            rm "$temp_file"
        fi
    else
        log "ERROR: FFMPEG failed. Keeping original."
        rm "$temp_file" 2>/dev/null
    fi

done
