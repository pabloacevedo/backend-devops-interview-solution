from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVector
from django.db import models
from django.utils import timezone


class User(models.Model):
    username = models.CharField(max_length=64, unique=True)
    # Indexed: /api/users/find looks users up by email. Without this it's a seq scan.
    email = models.CharField(max_length=255, db_index=True)
    display_name = models.CharField(max_length=128)
    bio = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self) -> str:
        return self.username


class Tag(models.Model):
    name = models.CharField(max_length=64, unique=True)
    slug = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self) -> str:
        return self.name


class Post(models.Model):
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name="posts")
    title = models.CharField(max_length=255)
    body = models.TextField()
    is_published = models.BooleanField(default=True)
    view_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    tags = models.ManyToManyField(Tag, related_name="posts", blank=True)

    class Meta:
        indexes = [
            # Covers the list/by-tag endpoints: filter is_published, then
            # ORDER BY created_at DESC. A composite (is_published, -created_at)
            # lets Postgres satisfy both the filter and the sort from one index,
            # avoiding a full scan + in-memory sort over ~100k rows.
            models.Index(fields=["is_published", "-created_at"], name="post_pub_created_idx"),
            # GIN index over the full-text vector of title+body, so /api/posts/search
            # can use @@ (to_tsquery) instead of ILIKE '%q%'. ILIKE can't use a
            # B-tree (leading wildcard), so a rare term forces a seq scan of all
            # ~100k rows; this index turns that into an index lookup.
            GinIndex(
                SearchVector("title", "body", config="english"),
                name="post_search_gin_idx",
            ),
        ]

    def __str__(self) -> str:
        return self.title


class Comment(models.Model):
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="comments")
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name="comments")
    body = models.TextField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            # Post detail lists a post's comments ordered by created_at. Django
            # already indexes the post FK; this composite also covers the sort.
            models.Index(fields=["post", "created_at"], name="comment_post_created_idx"),
        ]
