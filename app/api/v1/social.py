# chatup/backend/app/api/v1/social.py
import os
import re
import uuid
import logging
from typing import List, Optional
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc, or_
from sqlalchemy.orm.attributes import flag_modified
import cloudinary
import cloudinary.uploader

from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.ws_manager import manager
from app.models.tenant import Tenant
from app.models.social import SocialPost, PostLike, PostComment
from app.models.user import User, UserRole
from app.schemas.social import (
    PostCreateRequest,
    PostUpdateRequest,
    PostResponse,
    CommentCreate,
    CommentResponse,
)

logger = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/social", tags=["Club Social Wall"])

# Configure Cloudinary credentials from Environment Variables
cloudinary_cloud_name = os.getenv("CLOUDINARY_CLOUD_NAME")
cloudinary_api_key = os.getenv("CLOUDINARY_API_KEY")
cloudinary_api_secret = os.getenv("CLOUDINARY_API_SECRET")

if cloudinary_cloud_name and cloudinary_api_key and cloudinary_api_secret:
    cloudinary.config(
        cloud_name=cloudinary_cloud_name.strip(),
        api_key=cloudinary_api_key.strip(),
        api_secret=cloudinary_api_secret.strip(),
        secure=True,
    )
elif os.getenv("CLOUDINARY_URL"):
    cloudinary.config(secure=True)


class SocialFeedSettings(BaseModel):
    share_with_district: bool = False
    district_name: Optional[str] = None
    can_manage: bool = False


class UpdateSocialFeedSettings(BaseModel):
    share_with_district: bool


def _extract_district_code(district_str: Optional[str]) -> str:
    if not district_str:
        return ""
    match = re.search(r"(\d{3}-[A-Za-z]+)", district_str)
    if match:
        return match.group(1).upper()
    clean = re.sub(r"\(.*?\)", "", district_str)
    return clean.replace("Lions", "").replace("District", "").strip().lower()


async def _get_eligible_tenant_ids_for_user(user: User, db: AsyncSession) -> List[uuid.UUID]:
    """
    Returns the list of tenant IDs whose posts this user is allowed to see:
    1. By default: strictly the user's own tenant_id.
    2. If the user's club President has enabled 'share_wall_with_district' AND the club
       has a valid district, include sibling clubs in the same district that ALSO have
       'share_wall_with_district' enabled.
    """
    if not user.tenant_id:
        return []

    my_club = (
        await db.execute(select(Tenant).where(Tenant.id == user.tenant_id))
    ).scalar_one_or_none()
    if not my_club:
        return [user.tenant_id]

    my_features = my_club.features or {}
    share_enabled = bool(my_features.get("share_wall_with_district", False))
    my_dist_code = _extract_district_code(my_club.district)
    org_type = my_features.get("org_type", "LIONS")

    # Standalone clubs never share across tenants
    if not share_enabled or not my_dist_code or org_type == "STANDALONE":
        return [user.tenant_id]

    # Query all active clubs to find siblings in the exact same district with sharing enabled
    all_clubs = (
        await db.execute(
            select(Tenant).where(Tenant.is_active == True, Tenant.id != user.tenant_id)
        )
    ).scalars().all()

    eligible = [user.tenant_id]
    for c in all_clubs:
        c_feat = c.features or {}
        if not c_feat.get("share_wall_with_district", False):
            continue
        if c_feat.get("org_type", "LIONS") == "STANDALONE":
            continue
        c_code = _extract_district_code(c.district)
        if (c_code and c_code == my_dist_code) or (c.district and c.district == my_club.district):
            eligible.append(c.id)

    return eligible


@router.get("/settings", response_model=SocialFeedSettings)
async def get_social_feed_settings(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Returns the club's current social wall district-sharing status."""
    if not current_user.tenant_id:
        return SocialFeedSettings(share_with_district=False, can_manage=False)

    club = (
        await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    ).scalar_one_or_none()
    if not club:
        return SocialFeedSettings(share_with_district=False, can_manage=False)

    feat = club.features or {}
    can_manage = current_user.role in [
        UserRole.SUPER_ADMIN,
        UserRole.PRESIDENT,
        UserRole.VICE_PRESIDENT,
    ]
    return SocialFeedSettings(
        share_with_district=bool(feat.get("share_wall_with_district", False)),
        district_name=club.district,
        can_manage=can_manage,
    )


@router.post("/settings", response_model=SocialFeedSettings)
async def update_social_feed_settings(
    payload: UpdateSocialFeedSettings,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Allows Club President or Vice President to toggle sharing wall posts with same-district clubs."""
    if current_user.role not in [
        UserRole.SUPER_ADMIN,
        UserRole.PRESIDENT,
        UserRole.VICE_PRESIDENT,
    ]:
        raise HTTPException(
            status_code=403,
            detail="Only the Club President can configure social wall district sharing",
        )

    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="User has no club workspace")

    club = (
        await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    ).scalar_one_or_none()
    if not club:
        raise HTTPException(status_code=404, detail="Club not found")

    features = dict(club.features or {})
    features["share_wall_with_district"] = bool(payload.share_with_district)
    club.features = features
    flag_modified(club, "features")

    await db.commit()
    await db.refresh(club)

    try:
        await manager.broadcast_to_tenant(
            str(club.id).lower(),
            {"type": "SOCIAL_FEED_SETTINGS_UPDATED"},
        )
    except Exception:
        pass

    return SocialFeedSettings(
        share_with_district=bool(features.get("share_wall_with_district", False)),
        district_name=club.district,
        can_manage=True,
    )


@router.post("/upload-images")
async def upload_multiple_images(
    files: List[UploadFile] = File(default=[]),
    file: Optional[UploadFile] = File(default=None),
    current_user: User = Depends(get_current_user),
):
    upload_list = list(files)
    if file and file not in upload_list:
        upload_list.append(file)

    if not upload_list:
        raise HTTPException(status_code=400, detail="No image files provided")

    saved_urls = []

    tenant_folder = str(current_user.tenant_id or "shared").lower()

    for f in upload_list:
        try:
            f.file.seek(0)
            upload_result = cloudinary.uploader.upload(
                f.file,
                folder=f"chatup_social/{tenant_folder}",
                resource_type="image",
                use_filename=False,
                unique_filename=True,
            )

            secure_url = upload_result.get("secure_url")
            if secure_url:
                saved_urls.append(secure_url)
            else:
                logger.error("Cloudinary failed to return a secure URL for file: %s", f.filename)

        except Exception as e:
            logger.error("Cloudinary upload exception for %s: %s", f.filename, str(e))
            continue

    if not saved_urls:
        raise HTTPException(
            status_code=500,
            detail="Failed to upload photos to cloud storage. Please check Cloudinary configuration.",
        )

    return {"status": "success", "image_urls": saved_urls}


@router.get("/posts", response_model=List[PostResponse])
async def list_social_posts(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Returns social feed posts strictly isolated to the user's club,
    or expanded to sibling district clubs ONLY if district sharing is mutually enabled.
    """
    if not current_user.tenant_id and current_user.role != UserRole.SUPER_ADMIN:
        return []

    query = (
        select(SocialPost, User.full_name, User.role, Tenant.name)
        .outerjoin(User, SocialPost.author_id == User.id)
        .outerjoin(Tenant, SocialPost.tenant_id == Tenant.id)
    )

    if current_user.role != UserRole.SUPER_ADMIN:
        eligible_tenant_ids = await _get_eligible_tenant_ids_for_user(current_user, db)
        if not eligible_tenant_ids:
            return []
        query = query.where(SocialPost.tenant_id.in_(eligible_tenant_ids))

    query = query.order_by(desc(SocialPost.created_at))
    result = await db.execute(query)
    rows = result.all()

    response_list = []
    for post, author_name, author_role, club_name in rows:
        likes_res = await db.execute(select(PostLike).where(PostLike.post_id == post.id))
        likes = likes_res.scalars().all()
        likes_count = len(likes)
        is_liked_by_me = any(l.user_id == current_user.id for l in likes)

        comments_res = await db.execute(
            select(PostComment, User.full_name)
            .join(User, PostComment.user_id == User.id)
            .where(PostComment.post_id == post.id)
            .order_by(PostComment.created_at.asc())
        )
        comments_list = [
            CommentResponse(
                id=c.id,
                user_id=c.user_id,
                author_name=c_name or "Member",
                content=c.content,
                created_at=c.created_at,
            )
            for c, c_name in comments_res.all()
        ]

        combined_images = list(post.image_urls or [])
        if post.image_url and post.image_url not in combined_images:
            combined_images.insert(0, post.image_url)

        # Append club_name in role/author string if post is from another club in the same district
        is_other_club = bool(
            current_user.tenant_id
            and post.tenant_id
            and post.tenant_id != current_user.tenant_id
        )
        display_author = f"{author_name} ({club_name})" if is_other_club and club_name else (author_name or "Club Member")

        response_list.append(
            PostResponse(
                id=post.id,
                tenant_id=post.tenant_id or current_user.tenant_id or uuid.uuid4(),
                author_id=post.author_id,
                author_name=display_author,
                author_role=author_role.value if author_role and hasattr(author_role, "value") else str(author_role or "MEMBER"),
                caption=post.caption,
                image_url=post.image_url,
                image_urls=combined_images,
                created_at=post.created_at,
                likes_count=likes_count,
                is_liked_by_me=is_liked_by_me,
                comments=comments_list,
            )
        )

    return response_list


@router.post("/posts", response_model=PostResponse)
async def create_social_post(
    req: PostCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="User does not belong to a club")

    all_imgs = list(req.image_urls or [])
    if req.image_url and req.image_url not in all_imgs:
        all_imgs.insert(0, req.image_url)

    first_img = all_imgs[0] if all_imgs else None

    post = SocialPost(
        tenant_id=current_user.tenant_id,
        author_id=current_user.id,
        caption=req.caption,
        image_url=first_img,
        image_urls=all_imgs,
    )
    db.add(post)
    await db.commit()
    await db.refresh(post)

    # Broadcast strictly to this club + sibling district clubs (only if sharing enabled)
    eligible_tenant_ids = await _get_eligible_tenant_ids_for_user(current_user, db)
    for t_id in eligible_tenant_ids:
        try:
            await manager.broadcast_to_tenant(
                str(t_id).lower(),
                {"type": "SOCIAL_POST_CREATED", "post_id": str(post.id)},
            )
        except Exception:
            pass

    user_role_str = (
        current_user.role.value
        if hasattr(current_user.role, "value")
        else str(current_user.role or "MEMBER")
    )

    return PostResponse(
        id=post.id,
        tenant_id=post.tenant_id,
        author_id=post.author_id,
        author_name=current_user.full_name,
        author_role=user_role_str,
        caption=post.caption,
        image_url=post.image_url,
        image_urls=post.image_urls or [],
        created_at=post.created_at,
        likes_count=0,
        is_liked_by_me=False,
        comments=[],
    )


@router.put("/posts/{post_id}", response_model=PostResponse)
async def update_social_post(
    post_id: uuid.UUID,
    req: PostUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    post = (await db.execute(select(SocialPost).where(SocialPost.id == post_id))).scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")

    is_author = post.author_id == current_user.id
    is_moderator = (
        current_user.role in [UserRole.SUPER_ADMIN, UserRole.PRESIDENT]
        and (current_user.tenant_id == post.tenant_id or current_user.role == UserRole.SUPER_ADMIN)
    )

    if not is_author and not is_moderator:
        raise HTTPException(status_code=403, detail="Permission denied to edit this post")

    all_imgs = list(req.image_urls or [])
    post.caption = req.caption
    post.image_urls = all_imgs
    post.image_url = all_imgs[0] if all_imgs else None

    await db.commit()
    await db.refresh(post)

    eligible_tenant_ids = await _get_eligible_tenant_ids_for_user(current_user, db)
    for t_id in eligible_tenant_ids:
        try:
            await manager.broadcast_to_tenant(
                str(t_id).lower(),
                {"type": "SOCIAL_POST_UPDATED", "post_id": str(post.id)},
            )
        except Exception:
            pass

    user_role_str = (
        current_user.role.value
        if hasattr(current_user.role, "value")
        else str(current_user.role or "MEMBER")
    )

    return PostResponse(
        id=post.id,
        tenant_id=post.tenant_id,
        author_id=post.author_id,
        author_name=current_user.full_name,
        author_role=user_role_str,
        caption=post.caption,
        image_url=post.image_url,
        image_urls=post.image_urls or [],
        created_at=post.created_at,
        likes_count=0,
        is_liked_by_me=False,
        comments=[],
    )


@router.delete("/posts/{post_id}")
async def delete_social_post(
    post_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    post = (await db.execute(select(SocialPost).where(SocialPost.id == post_id))).scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")

    is_author = post.author_id == current_user.id
    is_moderator = (
        current_user.role in [UserRole.SUPER_ADMIN, UserRole.PRESIDENT, UserRole.SECRETARY]
        and (current_user.tenant_id == post.tenant_id or current_user.role == UserRole.SUPER_ADMIN)
    )

    if not is_author and not is_moderator:
        raise HTTPException(status_code=403, detail="Permission denied to delete this post")

    eligible_tenant_ids = await _get_eligible_tenant_ids_for_user(current_user, db)
    await db.delete(post)
    await db.commit()

    for t_id in eligible_tenant_ids:
        try:
            await manager.broadcast_to_tenant(
                str(t_id).lower(),
                {"type": "SOCIAL_POST_DELETED", "post_id": str(post_id)},
            )
        except Exception:
            pass

    return {"status": "success", "message": "Post deleted successfully"}


@router.post("/posts/{post_id}/like")
async def toggle_post_like(
    post_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    post = (await db.execute(select(SocialPost).where(SocialPost.id == post_id))).scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")

    # Ensure current user has permission to see and interact with this post
    if current_user.role != UserRole.SUPER_ADMIN:
        eligible_tenant_ids = await _get_eligible_tenant_ids_for_user(current_user, db)
        if post.tenant_id not in eligible_tenant_ids:
            raise HTTPException(status_code=403, detail="Access denied to this post")

    existing = (
        await db.execute(
            select(PostLike).where(PostLike.post_id == post_id, PostLike.user_id == current_user.id)
        )
    ).scalar_one_or_none()

    if existing:
        await db.delete(existing)
        liked = False
    else:
        db.add(PostLike(post_id=post_id, user_id=current_user.id))
        liked = True

    await db.commit()

    eligible_tenant_ids = await _get_eligible_tenant_ids_for_user(current_user, db)
    for t_id in eligible_tenant_ids:
        try:
            await manager.broadcast_to_tenant(
                str(t_id).lower(),
                {"type": "SOCIAL_POST_LIKED", "post_id": str(post.id)},
            )
        except Exception:
            pass

    return {"status": "success", "liked": liked}


@router.post("/posts/{post_id}/comments", response_model=CommentResponse)
async def add_post_comment(
    post_id: uuid.UUID,
    req: CommentCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    post = (await db.execute(select(SocialPost).where(SocialPost.id == post_id))).scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")

    if current_user.role != UserRole.SUPER_ADMIN:
        eligible_tenant_ids = await _get_eligible_tenant_ids_for_user(current_user, db)
        if post.tenant_id not in eligible_tenant_ids:
            raise HTTPException(status_code=403, detail="Access denied to this post")

    content = req.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Comment cannot be empty")

    comment = PostComment(
        post_id=post_id,
        user_id=current_user.id,
        content=content,
    )
    db.add(comment)
    await db.commit()
    await db.refresh(comment)

    eligible_tenant_ids = await _get_eligible_tenant_ids_for_user(current_user, db)
    for t_id in eligible_tenant_ids:
        try:
            await manager.broadcast_to_tenant(
                str(t_id).lower(),
                {"type": "SOCIAL_POST_COMMENTED", "post_id": str(post.id)},
            )
        except Exception:
            pass

    return CommentResponse(
        id=comment.id,
        user_id=comment.user_id,
        author_name=current_user.full_name,
        content=comment.content,
        created_at=comment.created_at,
    )