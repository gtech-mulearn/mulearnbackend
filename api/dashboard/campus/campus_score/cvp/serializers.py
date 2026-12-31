from rest_framework import serializers

from db.campus_submission import CampusCvpTask


class CvpTaskWriteSerializer(serializers.Serializer):
    """Create (every field but status required) and edit (partial=True).
    Context on edit: {"task": CampusCvpTask}, so dates compare against stored values."""

    title = serializers.CharField(max_length=150)
    description = serializers.CharField()
    deliverables = serializers.CharField()
    start_date = serializers.DateField()
    end_date = serializers.DateField()
    status = serializers.ChoiceField(choices=CampusCvpTask.Status.choices, required=False)

    def validate(self, attrs):
        task = self.context.get("task")
        start = attrs.get("start_date", task.start_date if task else None)
        end = attrs.get("end_date", task.end_date if task else None)
        if start and end and end < start:
            raise serializers.ValidationError({"end_date": "Can't be before start_date."})
        return attrs


def task_data(task, extra=None):
    return {
        "id": task.id,
        "title": task.title,
        "description": task.description,
        "deliverables": task.deliverables,
        "start_date": task.start_date,
        "end_date": task.end_date,
        "status": task.status,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        **(extra or {}),
    }
