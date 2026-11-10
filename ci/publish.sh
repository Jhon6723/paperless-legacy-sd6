#!/bin/sh
set -eu

: "${IMAGE_REPOSITORY:?}"
: "${CI_COMMIT_SHA:?}"
: "${CANDIDATE_IMAGE:?}"

published_image="${IMAGE_REPOSITORY}:${CI_COMMIT_SHA}"
docker buildx imagetools create --prefer-index=false \
  --tag "$published_image" "$CANDIDATE_IMAGE"
docker buildx imagetools inspect "$published_image" > published-manifest.txt
published_digest="$(awk '$1 == "Digest:" { print $2; exit }' published-manifest.txt)"
test "$published_digest" = "${CANDIDATE_IMAGE##*@}"

case "${CI_COMMIT_BRANCH:-}" in
  develop) alias_tag=develop ;;
  main) alias_tag=latest ;;
  *) alias_tag= ;;
esac
if [ -n "$alias_tag" ]; then
  docker buildx imagetools create --prefer-index=false \
    --tag "${IMAGE_REPOSITORY}:${alias_tag}" "$CANDIDATE_IMAGE"
fi

printf 'PUBLISHED_IMAGE=%s\nPUBLISHED_IMAGE_DIGEST=%s@%s\n' \
  "$published_image" "$IMAGE_REPOSITORY" "$published_digest" > publication.env
cat publication.env
