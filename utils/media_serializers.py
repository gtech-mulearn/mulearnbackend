"""
Avoid one image query per row in list responses.

InterestGroup.cover_image / icon_image / *_media_id read media_attachment rows.
A serializer used with many=True and these fields sets

    class Meta:
        list_serializer_class = IgImagesListSerializer          # rows are IGs
        list_serializer_class = ig_images_list_serializer("ig")  # rows have .ig

so the images of the whole page are loaded in one query per role.
"""
from rest_framework import serializers


def ig_images_list_serializer(path=""):
    """ListSerializer class that preloads IG images; `path` leads from a row to its IG."""

    class _IgImagesListSerializer(serializers.ListSerializer):
        def to_representation(self, data):
            from db.task import InterestGroup

            items = list(data.all() if hasattr(data, "all") else data)
            igs = []
            for item in items:
                ig = item
                for part in filter(None, path.split(".")):
                    ig = getattr(ig, part, None)
                if isinstance(ig, InterestGroup):
                    igs.append(ig)
            InterestGroup.prefetch_images(igs)
            return super().to_representation(items)

    return _IgImagesListSerializer


IgImagesListSerializer = ig_images_list_serializer()
