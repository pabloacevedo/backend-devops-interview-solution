from django.contrib.postgres.search import SearchQuery, SearchVector
from django.db.models import F
from django.shortcuts import get_object_or_404
from ninja import Router
from ninja.pagination import paginate

from blog.models import Comment, Post, Tag, User
from blog.schemas import (
    CommentCreateIn,
    CommentCreateOut,
    PostCreateIn,
    PostCreateOut,
    PostDetailOut,
    PostListOut,
    UserDetailOut,
)

router = Router()

# Must match the SearchVector in the GinIndex on Post so the @@ query hits the
# index instead of recomputing to_tsvector per row.
_SEARCH_VECTOR = SearchVector("title", "body", config="english")


# select_related pulls the author in the same query (kills the per-post author
# lookup); prefetch_related fetches all tags in one extra query instead of one
# per post. Together they turn an O(n) query storm into a small constant.
# Returning the QuerySet (not a materialized list) lets @paginate push LIMIT/OFFSET
# down to Postgres, so we read one page instead of every published post.
_POST_LIST_QS = Post.objects.select_related("author").prefetch_related("tags")


@router.get("/posts", response=list[PostListOut])
@paginate
def list_posts(request):
    return _POST_LIST_QS.filter(is_published=True).order_by("-created_at")


@router.get("/posts/search", response=list[PostListOut])
@paginate
def search_posts(request, q: str):
    # Postgres full-text search. Annotating with the same SearchVector expression
    # that backs the GIN index lets the @@ match use that index, so a rare term no
    # longer forces a seq scan over every post (ILIKE '%q%' couldn't be indexed).
    query = SearchQuery(q, config="english")
    return (
        _POST_LIST_QS.filter(is_published=True)
        .annotate(search=_SEARCH_VECTOR)
        .filter(search=query)
        .order_by("-created_at")
    )


@router.get("/posts/by-tag/{slug}", response=list[PostListOut])
@paginate
def posts_by_tag(request, slug: str):
    tag = get_object_or_404(Tag, slug=slug)
    return _POST_LIST_QS.filter(tags=tag, is_published=True).order_by("-created_at")


@router.get("/posts/{post_id}", response=PostDetailOut)
def get_post(request, post_id: int):
    post = get_object_or_404(
        Post.objects.select_related("author").prefetch_related("tags"), id=post_id
    )
    # Increment atomically in the DB instead of read-modify-write from Python.
    # A targeted UPDATE avoids rewriting every column and, unlike post.save(),
    # doesn't fire the auto_now bump to updated_at (a read shouldn't touch it).
    # Mirror the increment locally so the response shows the new count.
    Post.objects.filter(id=post.id).update(view_count=F("view_count") + 1)
    post.view_count += 1

    comments = list(
        post.comments.select_related("author").order_by("created_at")
    )
    return {
        "id": post.id,
        "title": post.title,
        "body": post.body,
        "author": post.author,
        "tags": list(post.tags.all()),
        "comments": [
            {
                "id": c.id,
                "author": c.author,
                "body": c.body,
                "created_at": c.created_at,
            }
            for c in comments
        ],
        "view_count": post.view_count,
        "created_at": post.created_at,
        "updated_at": post.updated_at,
    }


@router.post("/posts", response=PostCreateOut)
def create_post(request, payload: PostCreateIn):
    author = get_object_or_404(User, id=payload.author_id)
    post = Post.objects.create(
        author=author,
        title=payload.title,
        body=payload.body,
    )
    for slug in payload.tag_slugs:
        tag = Tag.objects.get(slug=slug)
        post.tags.add(tag)
    return {"id": post.id, "title": post.title}


@router.post("/posts/{post_id}/comments", response=CommentCreateOut)
def create_comment(request, post_id: int, payload: CommentCreateIn):
    post = get_object_or_404(Post, id=post_id)
    author = get_object_or_404(User, id=payload.author_id)
    comment = Comment.objects.create(post=post, author=author, body=payload.body)
    return {"id": comment.id}


@router.get("/users/find", response=UserDetailOut)
def find_user_by_email(request, email: str):
    user = get_object_or_404(User, email=email)
    return _user_detail(user)


@router.get("/users/{user_id}", response=UserDetailOut)
def get_user(request, user_id: int):
    user = get_object_or_404(User, id=user_id)
    return _user_detail(user)


def _user_detail(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "email": user.email,
        "bio": user.bio,
        "post_count": user.posts.count(),
        "comment_count": user.comments.count(),
    }
