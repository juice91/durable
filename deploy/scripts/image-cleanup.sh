#!/usr/bin/env bash
# Removes old versions of the images up.sh builds, so they do not fill the VM's disk.
# Sourced after lib.sh by up.sh, which calls it only after a successful rollout, in a subshell: nothing here may fail a
# deploy.

# Versions that stay beside the running one: the ones that can be put back at once, without a build.
previous_versions_kept=2

# One line per object, fields separated by "|": kind, namespace, name, owner, Deployment revision, images. Every place
# an object can name an image is listed; the ones an object does not have print nothing.
image_objects_jsonpath='{range .items[*]}{.kind}|{.metadata.namespace}|{.metadata.name}|{.metadata.ownerReferences[*].name}|{.metadata.annotations.deployment\.kubernetes\.io/revision}|{.spec.containers[*].image} {.spec.initContainers[*].image} {.spec.template.spec.containers[*].image} {.spec.template.spec.initContainers[*].image} {.spec.jobTemplate.spec.template.spec.containers[*].image} {.spec.jobTemplate.spec.template.spec.initContainers[*].image}{"\n"}{end}'

# "host 120 GB, VM 40 GB": the volume that holds ~/.colima (what the disk check measures) and Docker's disk in the VM.
# Space freed in the VM is reused by the next build; the host's figure falls behind until the VM trims its disk.
image_free_space() {
  local dir=${COLIMA_HOME:-${HOME}/.colima} host vm
  [[ -d "$dir" ]] || dir=$HOME
  host=$(df -Pk "$dir" 2>/dev/null | awk 'NR == 2 && $4 ~ /^[0-9]+$/ {printf "%d GB", $4 / 1048576}') || host=""
  vm=$(colima ssh -p "$PROFILE" -- df -Pk /var/lib/docker 2>/dev/null </dev/null \
    | awk 'NR == 2 && $4 ~ /^[0-9]+$/ {printf "%d GB", $4 / 1048576}') || vm=""
  printf 'host %s, VM %s\n' "${host:-unknown}" "${vm:-unknown}"
}

# True when both the Deployment NAME in NAMESPACE and one of its ReplicaSets name IMAGE: without that the list is not the
# whole truth about what runs, or about what ran.
image_list_names() { # OBJECTS NAME IMAGE
  awk -F'|' -v ns="$NAMESPACE" -v name="$2" -v image="$3" '
    $2 != ns {next}
    {
      found = 0
      n = split($6, words, " ")
      for (i = 1; i <= n; i++) { sub(/^docker\.io\/library\//, "", words[i]); if (words[i] == image) found = 1 }
    }
    found && $1 == "Deployment" && $3 == name {deployment = 1}
    found && $1 == "ReplicaSet" && $4 == name {replicaset = 1}
    END {exit !(deployment && replicaset)}
  ' <<<"$1"
}

# Prints "keep|TAG|why" and "remove|TAG" for the tags of one image name. IMAGES is "<tag> <created>" lines, newest first.
# Only tags that are a commit id are looked at: other tags were not made by up.sh.
#   - "ran before" comes from the ReplicaSet revisions of the Deployments, never from the build date: a build from cache
#     keeps an old date. Every Deployment in any namespace counts, so a second installation keeps its versions too.
#   - Only when the cluster knows fewer than two earlier versions of this Deployment do the newest builds fill the gap.
#   - A tag that any other object names stays, whatever its age.
plan_image_removal() { # REPOSITORY RUNNING_TAG DEPLOYMENT IMAGES OBJECTS
  awk -v repo="$1" -v running="$2" -v own="${NAMESPACE}/$3" -v keep="$previous_versions_kept" '
    part == 1 {
      split($0, f, " ")
      if (length(f[1]) >= 12 && f[1] !~ /[^0-9a-f]/) { tags[++count] = f[1]; exists[f[1]] = 1 }
      next
    }
    {
      split($0, f, "|")
      n = split(f[6], words, " ")
      for (i = 1; i <= n; i++) {
        sub(/^docker\.io\/library\//, "", words[i])
        if (index(words[i], repo ":") != 1) continue
        tag = substr(words[i], length(repo) + 2)
        if (f[1] != "ReplicaSet") { if (!(tag in named)) named[tag] = f[1] " " f[2] "/" f[3]; continue }
        if (f[4] == "") continue
        group = f[2] "/" f[4]
        size[group]++
        revision[group, size[group]] = f[5] + 0
        ran_tag[group, size[group]] = tag
      }
    }
    END {
      for (group in size) {
        # The running version and the ones before it, newest revision first.
        taken = (group == own) ? 0 : -1
        split("", seen)
        while (taken < keep) {
          best = 0
          for (i = 1; i <= size[group]; i++)
            if (!((group, i) in used) && (!best || revision[group, i] > revision[group, best])) best = i
          if (!best) break
          used[group, best] = 1
          tag = ran_tag[group, best]
          if ((tag in seen) || !(tag in exists) || (group == own && tag == running)) continue
          seen[tag] = 1
          ran[tag] = 1
          taken++
        }
        if (group == own) earlier = taken
      }
      for (i = 1; i <= count && earlier < keep; i++)
        if (tags[i] != running && !(tags[i] in ran) && !(tags[i] in named)) { by_date[tags[i]] = 1; earlier++ }
      print "keep|" running "|running"
      for (i = 1; i <= count; i++) if (tags[i] != running && (tags[i] in ran)) print "keep|" tags[i] "|ran before"
      for (i = 1; i <= count; i++)
        if (tags[i] in by_date) print "keep|" tags[i] "|by build date: the cluster knows fewer than " keep " earlier versions"
      for (i = 1; i <= count; i++) {
        tag = tags[i]
        if (tag == running || (tag in ran) || (tag in by_date)) continue
        if (tag in named) print "keep|" tag "|named by " named[tag]
        else print "remove|" tag
      }
    }
  ' part=1 <(printf '%s\n' "$4") part=2 <(printf '%s\n' "$5")
}

# Each argument is DEPLOYMENT=IMAGE:TAG, what was just rolled out in NAMESPACE.
remove_old_images() {
  local objects pair name image repo images plan action tag why output
  printf 'Old images: the running version and the %s before it stay.\n' "$previous_versions_kept"
  printf 'Free space before: %s.\n' "$(image_free_space)"
  objects=$(kubectl_for_profile get deployments,statefulsets,daemonsets,replicasets,cronjobs,jobs,pods --all-namespaces \
    -o "jsonpath=${image_objects_jsonpath}") || {
    printf 'Warning: old images were not removed: what the cluster runs could not be read.\n' >&2
    return 0
  }
  for pair in "$@"; do
    image_list_names "$objects" "${pair%%=*}" "${pair#*=}" || {
      printf 'Warning: old images were not removed: the list from the cluster looks incomplete (deployment/%s and its ReplicaSets do not name %s).\n' \
        "${pair%%=*}" "${pair#*=}" >&2
      return 0
    }
  done
  for pair in "$@"; do
    name=${pair%%=*}
    image=${pair#*=}
    repo=${image%:*}
    images=$(docker_for_profile image ls --format '{{.Tag}} {{.CreatedAt}}' "$repo") || images=""
    images=$(sort -k2 -r <<<"$images")
    grep -q "^${image##*:} " <<<"$images" || {
      printf 'Warning: old %s images were not removed: Docker does not list %s.\n' "$repo" "$image" >&2
      continue
    }
    plan=$(plan_image_removal "$repo" "${image##*:}" "$name" "$images" "$objects") || {
      printf 'Warning: old %s images were not removed: the versions could not be sorted out.\n' "$repo" >&2
      continue
    }
    while IFS='|' read -r action tag why; do
      if [[ "$action" == keep ]]; then
        printf '  kept    %s:%s (%s)\n' "$repo" "$tag" "$why"
      elif [[ "$action" == remove ]]; then
        # By name and tag, never forced: Docker refuses when a container still uses the image.
        if output=$(docker_for_profile image rm "${repo}:${tag}" 2>&1 </dev/null); then
          printf '  removed %s:%s\n' "$repo" "$tag"
        else
          printf 'Warning: %s:%s stays, Docker refused to remove it: %s\n' "$repo" "$tag" "${output%%$'\n'*}" >&2
        fi
      fi
    done <<<"$plan"
  done
  printf 'Free space after: %s.\n' "$(image_free_space)"
}
